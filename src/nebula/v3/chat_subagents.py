"""Core-owned subagents that run on a provider model or harness.

A parent provider turn delegates a task with ``start_subagent``. Core creates a
child conversation bound to the same provider, model and capabilities, runs it
as an ordinary background provider turn, and reports the child's final answer
back: as a ``wait_subagents`` tool result when the parent is waiting, as an
update Core hands the parent before its next tool step while it works, and as a
durable result message in the parent conversation once the parent is idle.
Children can delegate when their supervisor explicitly assigns that capability.

Parent and child talk both ways. The parent sends with ``message_subagent``: a
working child reads the message before its next step, a child waiting on a
question takes it as the answer, and a finished child runs another round with
it in the same conversation. The child sends with ``message_parent``,
optionally pausing until the parent replies; its messages reach the parent the
same way reports do. A question the parent cannot answer because its response
has ended is closed with that reason, so no child waits on an idle
conversation.

Every delivery fits the bound its receiver reads it under: a provider tool
result the model-delivery bound, a harness tool result or prompt its own. Only
news travels (a message not read, a report not received), what does not fit
waits for the next delivery, and a report or message too long for one result
reaches a working provider turn in numbered parts. Nothing counts as received
until it went out whole: a Core-added step once saved, a harness prompt once
the vendor accepted it.

A conversation working on a goal gives every subagent a goal of its own: an
objective and completion criteria, refused without them. The subagent declares
the outcome with ``report_goal_outcome``. Until it does, a round that ends is
followed by another one Core starts, while the parent's goal runs.

Every way a subagent ends reaches the parent: a start failure as the tool
error, and a finished, failed, stopped or interrupted round as a report that
carries the error, the tool steps that failed, the last step and any message
the child never read. A failure in Core's own bookkeeping fails the subagent
with that cause instead of leaving it running.

A harness chat (Codex, Grok) delegates the same way through the Nebula gateway
tools ``subagent.start``/``wait``/``list``/``message``/``stop``. Its children
run on the runtime and model the operator picked for that chat. The harness waits
inside the gateway call for a bounded time; while its turn runs, updates are
steered into it when the harness supports that, and whatever it has not
received is handed to it at the start of its next turn.
"""

from __future__ import annotations

from .runtime_holds import routable, unavailable_detail
from .async_utils import MaybeAsync, call_async

from .async_utils import resolve_workspace

import asyncio
import base64
import hashlib
import json
import re
from collections import OrderedDict
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Sequence,
    cast,
)
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field

from .deployment_protocol import BUTLER_HOME_PROJECT
from .diagnostics import create_diagnostic_task, record_caught_exception
from .chat_snapshot_parts import resolve_request_snapshot
from .environments import enabled_snapshot_ssh_ids
from .domain import (
    CHAT_SUBAGENT_TERMINAL_STATUSES,
    SUBAGENT_REPORTS_INSTRUCTION,
    AgentRun,
    Approval,
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatGoalUsageCharge,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatSubagent,
    ChatSubagentGoal,
    ChatSubagentMessage,
    ChatSubagentMessageDirection,
    ChatSubagentMessageStatus,
    ChatSubagentStatus,
    ChatTokenUsage,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessProfile,
    HarnessSession,
    ProviderProfile,
    RiskClass,
    RunStatus,
    ScopePolicy,
    ToolCallOrigin,
    utc_now,
)
from .providers import (
    REASONING_EFFORTS,
    SUBAGENT_EFFORTS,
    ReasoningEffort,
    SubagentEffort,
)
from .model_pricing import combined_billed_cost
from .runtime_platform import RuntimeToolComponents, require_project_scope
from .native_hooks import discover_native_hooks
from .mcp import catalog_mcp_profiles, mcp_tool_runtime_name, usable_mcp_tools
from .skill_catalog import SkillSelection, discover_skills, native_skill_roots
from .project_hold_gate import is_held
from .recovery_markers import CALLBACK_STALL_CAUSE, PROJECT_RUNTIME_STOP_CAUSE
from .storage import (
    REVISE_ATTEMPTS,
    ConflictError,
    NotFoundError,
    RevisionConflict,
    StoreTransaction,
    revise_latest,
)
from .tool_results import MAX_EXCERPT_BYTES, model_result_bytes
from .tools import (
    BudgetExhausted,
    CapacityReached,
    GuidedToolError,
    InvalidToolArguments,
    ToolBrokerError,
    ToolExecutionResult,
    ToolInvocation,
    ToolNotPermitted,
    ToolSpec,
    refused_before_execution,
)

if TYPE_CHECKING:
    from .chat import ChatService
    from .harnesses import HarnessRuntimeService
    from .storage import NebulaStore

# Subagents are unlimited unless the operator sets how many may run at once
# for a conversation. The ceiling only bounds that setting.
SUBAGENT_LIMIT_CEILING = 100
SUBAGENT_DEPTH_CEILING = 8
# A report's own bound (ChatSubagent.result). Delivery no longer needs a
# smaller one: a long report reaches the parent in parts.
RESULT_CHARACTERS = 20_000
# A report past RESULT_CHARACTERS keeps its opening and its end, where
# reports conclude, and says what was cut between them.
REPORT_TAIL_CHARACTERS = 3_000
MESSAGE_CHARACTERS = 20_000
RECENT_STEPS = 4
FINISHED_STEP_CACHE = 4_096
# Failed tool steps a report names; the count covers the rest.
REPORTED_TOOL_FAILURES = 8
# A harness waits inside one gateway call, which holds every other Nebula tool
# call of that session and must end well before the vendor's own tool timeout
# (Codex: 900 s). Unfinished children come back as still running. Harnesses
# whose timeout Nebula does not know wait for less (see harnesses.py).
HARNESS_WAIT_DEFAULT_SECONDS = 300
HARNESS_WAIT_MAX_SECONDS = 600
HARNESS_REPORT_CONTEXT_CHARACTERS = 40_000
# Every tool result a provider model receives must fit the model-delivery
# bound once serialized (tool_results.serialize_model_result); a larger one
# reaches the model only as a placeholder. Reports and messages are packed to
# fit, and one too long for a result of its own reaches a working turn in
# numbered parts, one Core-added step each. Nothing counts as received until
# it went out whole.
PROVIDER_RESULT_BYTES = MAX_EXCERPT_BYTES
# A harness receives subagent results as MCP tool output. Grok cuts a result
# above 20,000 bytes (its default MCP output cap), so results stay below it;
# one report or message larger than this on its own still goes whole.
HARNESS_RESULT_BYTES = 16_000
# Results Core adds before one provider routing step; the rest arrive before
# the next one.
CORE_DELIVERY_RESULTS = 8
# What a report carries besides its text (error, failed steps, unread
# messages), so its last part fits one result beside the subagent's status.
REPORT_DETAIL_BYTES = 4_096
# The contract a paused parent turn resumes against. Bump it only for a change
# a paused turn cannot continue with, such as a tool removed or renamed or an
# argument removed or retyped. Descriptions and new ToolSpec fields leave it
# alone, so a Core update resumes parents parked in wait_subagents.
SUBAGENT_TOOLS_CONTRACT = "subagents-v1"
# Before contract versions the digest hashed every ToolSpec field.
_LEGACY_SUBAGENT_DIGEST = re.compile(r"subagents-[0-9a-f]{16}")
SUBAGENT_TOOL_NAMES = frozenset(
    {
        "start_subagent",
        "list_subagent_capabilities",
        "wait_subagents",
        "list_subagents",
        "message_subagent",
        "stop_subagent",
    }
)
SUBAGENT_GOAL_TOOL_NAME = "report_goal_outcome"
SUBAGENT_CHILD_TOOL_NAMES = frozenset(
    {"message_parent", "read_parent_messages", SUBAGENT_GOAL_TOOL_NAME}
)
# On a child conversation and its turns' snapshots: it works on a goal.
SUBAGENT_GOAL_KEY = "subagent_goal"
# On a turn's request snapshot: its start tool offers ``goal``, so a start under
# a goal must give one. A turn an older Core prepared may still hold the tool
# without it, and finishes as it began.
SUBAGENT_GOALS_OFFERED_KEY = "subagent_goals_offered"
SUBAGENT_GOAL_REQUIRED = "subagents.goal_required"
# Rounds Core starts in a row for a subagent that keeps ending without
# declaring its goal's outcome. Then its parent, which can message it to go
# on, decides; a parent's message starts the count again.
SUBAGENT_GOAL_CONTINUATIONS = 5
# On a turn's request snapshot: it may read its subagents' reports but start no
# work, because nothing waits for a report that comes after it.
SUBAGENTS_CLOSED_KEY = "subagents_closed"


def subagent_capabilities_schema() -> dict[str, Any]:
    """Optional child-only choices; omitted fields keep the current inheritance."""

    return {
        "type": ["object", "null"],
        "properties": {
            "tool_names": {
                "type": "array",
                "maxItems": 128,
                "uniqueItems": True,
                "items": {"type": "string", "minLength": 1, "maxLength": 200},
                "description": "Exact tools the child may use, besides parent messaging. Empty means no other tools.",
            },
            "mcp_server_ids": {
                "type": "array",
                "maxItems": 64,
                "uniqueItems": True,
                "items": {"type": "string", "minLength": 1, "maxLength": 200},
                "description": "Enabled, probed project MCP servers to give this child. Empty means none.",
            },
            "hook_ids": {
                "type": "array",
                "maxItems": 32,
                "uniqueItems": True,
                "items": {"type": "string", "minLength": 1, "maxLength": 200},
                "description": "Project lifecycle hooks to run for this child. Empty or omitted means none.",
            },
            "include_knowledge": {
                "type": "boolean",
                "description": "Let this child use project knowledge, subject to the parent's cloud-sharing consent.",
            },
            "command_runtime": {
                "type": "boolean",
                "description": "Give this child the project's command runtime when it is ready.",
            },
            "allow_subagents": {
                "type": "boolean",
                "description": "Let this child delegate its own children, up to Core's depth ceiling.",
            },
            "max_active_subagents": {
                "type": ["integer", "null"],
                "minimum": 1,
                "maximum": SUBAGENT_LIMIT_CEILING,
                "description": "Maximum children this child may run at once; null means no limit.",
            },
            "skills": {
                "type": "array",
                "maxItems": 8,
                "uniqueItems": True,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1, "maxLength": 200},
                        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    },
                    "required": ["name", "path"],
                    "additionalProperties": False,
                },
                "description": "Exact project or installed skill catalog entries to give the child.",
            },
        },
        "additionalProperties": False,
    }


def subagent_goal_schema(*, nullable: bool = False) -> dict[str, Any]:
    """The goal a start gives its subagent."""

    return {
        "type": ["object", "null"] if nullable else "object",
        "properties": {
            "objective": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4_000,
                "description": "The result this subagent must achieve.",
            },
            "completion_criteria": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {"type": "string", "minLength": 1, "maxLength": 1_000},
                "description": "Checkable conditions that must all hold for the goal to be met.",
            },
        },
        "required": ["completion_criteria", "objective"],
        "additionalProperties": False,
        "description": "The subagent's own goal. Required while this conversation "
        "works on a goal: Core keeps the subagent working until it declares the "
        "goal met, with evidence for each criterion, or blocked.",
    }


def _goal_selection(value: Any, *, required: bool) -> ChatSubagentGoal | None:
    if value is None:
        if not required:
            return None
        raise GuidedToolError(
            "a subagent started in goal mode needs its own goal",
            code=SUBAGENT_GOAL_REQUIRED,
            category="invalid_arguments",
            problem="This conversation is working on a goal, so every subagent it "
            "starts needs a goal of its own. No subagent was started.",
            next_action="Call this tool again with the same arguments plus "
            "goal: {objective, completion_criteria}, where each criterion can be "
            "checked.",
            field="goal",
            before_execution=True,
        )
    objective = value.get("objective") if isinstance(value, dict) else None
    criteria = value.get("completion_criteria") if isinstance(value, dict) else None
    if (
        not isinstance(objective, str)
        or not objective.strip()
        or len(objective) > 4_000
        or not isinstance(criteria, list)
        or not 1 <= len(criteria) <= 20
        or not all(
            isinstance(item, str) and item.strip() and len(item) <= 1_000
            for item in criteria
        )
    ):
        raise refused_before_execution(
            InvalidToolArguments(
                "goal needs an objective and 1 to 20 non-empty completion_criteria"
            )
        )
    return ChatSubagentGoal(
        objective=objective.strip(),
        completion_criteria=[item.strip() for item in criteria],
    )


def _goal_brief(goal: ChatSubagentGoal) -> str:
    return (
        f"Your goal: {goal.objective}\nCompletion criteria:\n"
        + "\n".join(
            f"{index}. {item}" for index, item in enumerate(goal.completion_criteria, 1)
        )
        + f"\n\nWork until every criterion is met. Then call {SUBAGENT_GOAL_TOOL_NAME} "
        "with outcome met and evidence for each criterion, in order, and give your "
        "report. If something you cannot resolve stops you, call it with outcome "
        "blocked and say what is needed. If you finish without calling it, Core "
        "starts you again."
    )


def _goal_continue_prompt(goal: ChatSubagentGoal) -> str:
    return (
        "Nebula: your last response ended without declaring your goal's outcome, so "
        "the goal is still open. Continue from the work you already did; do not "
        "repeat it. The delegating assistant sees only your final report, so make "
        "it complete.\n\n" + _goal_brief(goal)
    )


def subagent_goal_state(record: ChatSubagent) -> str | None:
    """The goal's state as its parent and the operator read it."""

    if record.goal is None:
        return None
    if (
        record.goal.status == "active"
        and record.status in CHAT_SUBAGENT_TERMINAL_STATUSES
    ):
        return "not_met"
    return record.goal.status


def _goal_outcome_text(record: ChatSubagent) -> str:
    """What a finished subagent's report says about its goal."""

    goal = record.goal
    if goal is None:
        return ""
    if goal.status == "active":
        return (
            "Goal not met: it ended without declaring its goal met or blocked. "
            "Check its report against the criteria; message it to continue."
        )
    lines = [f"Goal {goal.status}: {goal.summary}"]
    lines.extend(
        f"- {criterion}: {evidence}"
        for criterion, evidence in zip(goal.completion_criteria, goal.evidence)
    )
    return "\n".join(lines)


def _report_body(record: ChatSubagent) -> str:
    return "\n\n".join(
        part for part in (_goal_outcome_text(record), record.result) if part
    )


def _capability_selection(
    value: dict[str, Any] | None, available_mcp_ids: list[str]
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {
        "tool_names",
        "mcp_server_ids",
        "hook_ids",
        "include_knowledge",
        "command_runtime",
        "allow_subagents",
        "max_active_subagents",
        "skills",
    }:
        raise refused_before_execution(
            InvalidToolArguments("invalid subagent capabilities")
        )
    selected: dict[str, Any] = {}
    for key, limit in (("tool_names", 128), ("mcp_server_ids", 64), ("hook_ids", 32)):
        if key not in value:
            continue
        items = value[key]
        if (
            not isinstance(items, list)
            or len(items) > limit
            or any(
                not isinstance(item, str) or not item or len(item) > 200
                for item in items
            )
            or len(set(items)) != len(items)
        ):
            raise refused_before_execution(
                InvalidToolArguments(f"invalid {key} selection")
            )
        selected[key] = items
    if "mcp_server_ids" in selected:
        unavailable = set(selected["mcp_server_ids"]) - set(available_mcp_ids)
        if unavailable:
            raise refused_before_execution(
                InvalidToolArguments(
                    "MCP servers are not enabled and probed for this project: "
                    + ", ".join(sorted(unavailable))
                )
            )
    for key in ("include_knowledge", "command_runtime", "allow_subagents"):
        if key in value:
            if not isinstance(value[key], bool):
                raise refused_before_execution(
                    InvalidToolArguments(f"invalid {key} selection")
                )
            selected[key] = value[key]
    if "max_active_subagents" in value:
        limit = value["max_active_subagents"]
        if limit is not None and (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= SUBAGENT_LIMIT_CEILING
        ):
            raise refused_before_execution(
                InvalidToolArguments("invalid max_active_subagents selection")
            )
        selected["max_active_subagents"] = limit
    if "skills" in value:
        raw = value["skills"]
        if not isinstance(raw, list) or len(raw) > 8:
            raise refused_before_execution(
                InvalidToolArguments("invalid skills selection")
            )
        try:
            skills = [SkillSelection.model_validate(item).model_dump() for item in raw]
        except ValueError as exc:
            raise refused_before_execution(InvalidToolArguments(str(exc))) from exc
        if len({item["path"] for item in skills}) != len(skills):
            raise refused_before_execution(
                InvalidToolArguments("duplicate subagent skill")
            )
        selected["skills"] = skills
    return selected or None


SUBAGENT_ROUTING_INSTRUCTIONS = """
Subagents: start_subagent delegates one independent, multi-step task to a child
assistant on the selected child runtime and, by default, the same tools; it returns immediately and runs in
parallel. Give it a complete, self-contained task. Do not delegate single
lookups. Choose tier on start_subagent for each task; Core picks the model.
bulk (the default) is for sweeps, command runs, log and index pulls and
mechanical edits. deep is for proofs, root-causing, exploit reasoning,
deciding between hypotheses, reviews and any task that says prove or resolve
every branch; split a large job so its bulk parts go to bulk. Choose
reasoning_effort on start_subagent for each task: high for
complex or ambiguous work, low for routine work. If omitted, the child runs at
low where its model offers it. An operator effort setting overrides
your choice when present. Call list_subagent_capabilities to discover exact tool
names, enabled MCP server IDs, project hooks and skill paths. Pass capabilities
on a start to narrow tools or MCP servers and assign skills, lifecycle hooks,
knowledge, the command runtime or subagents for that child. Omitted tool and
MCP fields inherit; an empty list grants none.
Hooks run only when explicitly assigned to the child.
While you work on a goal, every start needs a goal for the subagent: an
objective and checkable completion_criteria. Core keeps it working until it
declares that goal met or blocked; its report gives the evidence. The subagent
has your tools unless capabilities narrows them; never leave out one its
criteria need.
Call wait_subagents when you need their reports before answering;
subagents that finish after your answer report back in the conversation.
message_subagent sends a subagent new instructions or answers its question; a
finished subagent starts another round with it. Messages, questions and
reports that arrive while you work are delivered as list_subagents results. A
subagent waiting for your reply stays paused until you answer or your response
ends. Reports name what failed: the error, failed tool steps and unread
messages."""

SUBAGENT_TIERS = ("bulk", "deep")
# Where a bulk-tier subagent's check-in signal is kept on its record.
BULK_CHECK_IN_KEY = "bulk_check_in"
BULK_CHECK_IN_EVENT = "chat.subagent.bulk_check_in"
SUBAGENT_TIER_DESCRIPTION = (
    "Which runtime tier runs the task; Core picks the model, never you. bulk "
    "(default): sweeps, command runs, log and index pulls, file reads, "
    "mechanical edits. deep: proofs, root-causing, exploit reasoning, deciding "
    "between hypotheses, reviews, and any task that says prove or resolve "
    "every branch. Without a deep tier the task runs on bulk and the result "
    "says so."
)

HARNESS_TIER_INSTRUCTION = (
    "Choose tier on subagent.start for each task; Core picks the model: bulk "
    "(default) for sweeps, command runs, log and index pulls and mechanical "
    "edits, deep for proofs, root-causing, exploit reasoning, deciding between "
    "hypotheses, reviews and anything that says prove or resolve every branch. "
)

SUBAGENT_EFFORT_DESCRIPTION = (
    "How hard the subagent reasons. Omit for low, Nebula's default where the "
    "model offers it. Choose high for complex, ambiguous or multi-step work "
    "such as vulnerability reasoning, root-causing, or design; keep low for "
    "routine lookups, command runs, file reads and summaries. An operator "
    "effort setting overrides this choice."
)

SUBAGENT_CHILD_INSTRUCTIONS = """

You are a subagent. Another assistant working with the operator delegated one
task to you. Complete only that task with the available tools, then finish.
Your final answer is returned to that assistant as your report: lead with the
findings, keep it concise and factual, and say what you could not verify.
message_parent sends that assistant a message while you work: use it for a
finding it must act on before your report, or, with wait_for_reply, for a
decision only it can make. Do not send progress chatter. Its messages to you
arrive as read_parent_messages results and take precedence over the original
task where they differ."""

SUPERVISOR_APPROVAL_INSTRUCTIONS = (
    "A subagent is blocked on a tool approval. You own the child lifecycle: "
    "use stop_subagent, then message_subagent to restart it with safer or more "
    "specific instructions when appropriate. Do not leave the child waiting "
    "for the operator to manage directly."
)

PARENT_IDLE_NOTE = (
    "The delegating assistant is not working right now (its response has ended), "
    "so no reply is coming. Continue with your best judgment and state the "
    "assumption in your report. Your question was posted to its conversation."
)
GOAL_BUDGET_SUBAGENT_NOTE = "Token budget exhausted by subagent work."
# How each reason Core saves with a token budget pause begins. An operator's or
# Butler's own reason for a pause can mention the budget too.
_GOAL_BUDGET_PAUSES = (
    "Token budget exhausted ",
    "Goal token budget is exhausted.",
    "Goal token budget cannot fit ",
)
GOAL_BUDGET_STOP_NOTE = (
    "The goal's token budget ran out, so this subagent was stopped. Raise the "
    "budget and resume the goal to continue."
)
RETRACTED_NOTE = (
    "The operator edited the message this subagent was working for, so this "
    "was not delivered."
)
# Stop requests that reach Core's API come from the operator or Butler, never from
# the delegating assistant, so the report must not name that assistant.
REQUESTED_STOP_NOTE = (
    "The operator or Butler stopped this subagent; the delegating assistant did "
    "not. Do not start it again unless they ask."
)

PARENT_STOPPED_NOTE = (
    "The delegating response was stopped, so this subagent was stopped with it."
)
IDLE_QUESTION_NOTE = (
    "It asked while you were not working and continued without your answer. "
    "Reply with message_subagent if it still needs one."
)


def subagent_limit(value: Any) -> int | None:
    """The operator's running-at-once limit from a snapshot, if one was set."""

    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= SUBAGENT_LIMIT_CEILING else None


def subagent_routing_instructions(limit: int | None) -> str:
    """Routing instructions for a provider turn that may start subagents."""

    if limit is None:
        return SUBAGENT_ROUTING_INSTRUCTIONS
    return SUBAGENT_ROUTING_INSTRUCTIONS + (
        f" The operator allows at most {limit} running at once."
    )


def harness_subagent_instructions(
    model: str,
    wait_seconds: int = HARNESS_WAIT_DEFAULT_SECONDS,
    limit: int | None = None,
    forced_effort: str | None = None,
    harness_profile_id: str | None = None,
) -> str:
    """Developer instructions for a harness session with selected subagents."""

    if harness_profile_id:
        return (
            f"Harness subagents: subagent.start delegates independent work to a "
            f"child on the selected harness model {model}. It runs in its own "
            "conversation and reports back. Give complete, self-contained "
            "instructions. The child inherits the selected harness's project "
            "policy; capabilities may select MCP servers, knowledge, or the "
            "command runtime. It cannot delegate further. "
            + (f"At most {limit} run at once. " if limit is not None else "")
            + (
                f"The operator set every child to {forced_effort} effort. "
                if forced_effort
                else ""
            )
            + HARNESS_TIER_INSTRUCTION
            + f"Call subagent.wait for reports (up to {wait_seconds} seconds), "
            "subagent.message for new instructions or another round, and "
            "subagent.stop to cancel it."
        )

    effort_instruction = (
        f"The operator set every subagent to {forced_effort} effort. "
        if forced_effort
        else "Choose reasoning_effort on subagent.start for each task; "
        + (
            "omitted means the harness model default. "
            if harness_profile_id
            else "high for complex work, low for routine work; omitted means "
            "low where the model offers it. "
        )
    )
    return (
        ("Harness subagents: " if harness_profile_id else "Provider subagents: ")
        + "subagent.start hands one independent, multi-step task "
        f"to a child assistant on {'the selected harness' if harness_profile_id else 'the Nebula provider'} model {model} with this "
        "project's tools and MCP servers by default. Call "
        "subagent.capabilities to discover exact tool names, enabled MCP server "
        "IDs, project hooks and skill paths. Pass capabilities to subagent.start "
        "to narrow the child's tools or MCP servers and assign skills, lifecycle "
        "hooks, knowledge, the command runtime or subagents. Omitted tool and MCP fields "
        "inherit; an empty list grants none. "
        "Hooks run only when explicitly assigned. It returns immediately and "
        "runs in parallel"
        + (f"; at most {limit} run at once" if limit is not None else "")
        + ". Children "
        "cannot see this conversation, so give complete, self-contained "
        "instructions and the expected report. Do not delegate single lookups. "
        + effort_instruction
        + HARNESS_TIER_INSTRUCTION
        + "Call subagent.wait when you need their reports; it waits up to "
        f"{wait_seconds} seconds and returns anything still "
        "running, so call it again if needed. subagent.message sends a subagent "
        "new instructions or answers its question; a finished subagent starts "
        "another round with it. Subagents can message you and ask questions: "
        "their messages come back in subagent results and Nebula subagent "
        "updates, and a subagent waiting for your reply stays paused until you "
        "answer or your turn ends. Reports name what failed. Reports and "
        "messages that arrive after your turn ends are given to you at the start "
        "of your next turn. "
    )


_TERMINAL_TURN_STATUS = {
    ChatTurnStatus.COMPLETE: ChatSubagentStatus.COMPLETED,
    ChatTurnStatus.FAILED: ChatSubagentStatus.FAILED,
    ChatTurnStatus.CANCELLED: ChatSubagentStatus.STOPPED,
    ChatTurnStatus.INTERRUPTED: ChatSubagentStatus.INTERRUPTED,
}
_DETAIL_ARGUMENTS = ("command", "path", "query", "url", "target", "pattern", "name")
_FAILED_STEP_STATUSES = frozenset({"failed", "denied", "cancelled", "timed_out"})


class SubagentNotStarted(ToolBrokerError):
    """Core tried to start a subagent or its next round and could not.

    Not an argument error: the model reads the failure contract's
    ``execution_failed`` guidance and checks the subagents' state.
    """


class SubagentRoundSuperseded(Exception):
    """A round was prepared for a subagent that changed meanwhile.

    It was stopped, or another round or settle got there first; the prepared
    turn is cancelled before it runs.
    """


FOLLOW_UP_WAITING_NOTE = (
    "A follow-up message is queued for this conversation, so the wait ended "
    "without stopping any subagent. Finish this response now: the follow-up is "
    "delivered as the next message, and the subagents' reports reach this "
    "conversation when they finish."
)


async def follow_up_queued(store: Any, session_id: str) -> bool:
    """Whether a follow-up waits to be dispatched to this conversation."""

    from .chat_queue import follow_up_ready

    return await follow_up_ready(store, session_id)


class SubagentWaitPending(Exception):
    """Raised when a turn must pause: a parent until its subagents report, or
    a subagent until its parent replies.

    ``wait`` is kept on the paused tool step: ``{"ids", "mode"}`` for a parent,
    ``{"reply_to"}`` for a subagent's question.
    """

    def __init__(self, wait: dict[str, Any], summary: str):
        super().__init__(summary)
        self.wait = wait
        self.summary = summary


@dataclass
class ParentUpdate:
    """Messages and reports a parent has not received yet.

    ``messages`` and ``records`` are what ``views`` carry in full; ``left``
    counts news that did not fit and still waits, and ``omitted`` subagents
    without news that were not listed.
    """

    views: list[dict[str, Any]] = field(default_factory=list)
    messages: list[ChatSubagentMessage] = field(default_factory=list)
    records: list[ChatSubagent] = field(default_factory=list)
    output: dict[str, Any] = field(default_factory=dict)
    left: int = 0
    omitted: int = 0

    def __bool__(self) -> bool:
        return bool(self.messages or self.records)


@dataclass
class DeliveryItem:
    """One report or message a receiver has not had, as the view carrying it.

    ``make(text, part, last)`` builds that view for all of ``text`` or for one
    numbered part of it; only the last part carries the rest of the view.
    Items of one ``key`` keep their order; views with the same ``merge_key``
    share one entry of a result.
    """

    key: str
    text: str
    make: Callable[[str, str | None, bool], dict[str, Any]]
    source: Any = None
    merge_key: str | None = None

    def view(self) -> dict[str, Any]:
        return self.make(self.text, None, True)


@dataclass
class PackedResult:
    views: list[dict[str, Any]]
    # The items this result completes; a part before the last completes none.
    delivered: list[DeliveryItem]


@dataclass
class CoreDelivery:
    """Results Core adds to a working provider turn, one step each.

    ``commit`` records what they carry as received and runs only once every
    step is saved, so a crash in between delivers again instead of losing it.
    """

    tool_name: str
    results: list[tuple[dict[str, Any], str]]
    commit: MaybeAsync[[], None]


# Measured in place of a part's real number, so relabelling never grows it.
_PART_PLACEHOLDER = "999/999"

Render = Callable[[list[dict[str, Any]], bool], dict[str, Any]]
Fits = Callable[[dict[str, Any]], bool]


def provider_result_fits(output: dict[str, Any]) -> bool:
    return model_result_bytes(output) <= PROVIDER_RESULT_BYTES


def harness_result_fits(output: dict[str, Any]) -> bool:
    return model_result_bytes(output) <= HARNESS_RESULT_BYTES


def _merge_view(existing: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    merged = {**existing, **new}
    if "messages" in existing or "messages" in new:
        merged["messages"] = [*existing.get("messages", []), *new.get("messages", [])]
    return merged


def _with_view(
    keys: list[str | None],
    views: list[dict[str, Any]],
    item: DeliveryItem,
    view: dict[str, Any] | None = None,
) -> tuple[list[str | None], list[dict[str, Any]]]:
    view = item.view() if view is None else view
    if item.merge_key is not None and item.merge_key in keys:
        index = keys.index(item.merge_key)
        return keys, [
            *views[:index],
            _merge_view(views[index], view),
            *views[index + 1 :],
        ]
    return [*keys, item.merge_key], [*views, view]


def _parts(item: DeliveryItem, render: Render, fits: Fits) -> list[dict[str, Any]]:
    """``item`` in numbered parts that each fit a result on their own.

    Empty when not even an empty part fits, which bounded views rule out.
    """

    def fit(text: str, last: bool) -> bool:
        return fits(render([item.make(text, _PART_PLACEHOLDER, last)], True))

    if not fit("", True):
        return []
    chunks: list[str] = []
    rest = item.text
    while not fit(rest, True):
        # The longest prefix that fits as a part before the last.
        low, high, best = 1, len(rest), 0
        while low <= high:
            middle = (low + high) // 2
            if fit(rest[:middle], False):
                best, low = middle, middle + 1
            else:
                high = middle - 1
        if best == 0:
            return []
        chunks.append(rest[:best])
        rest = rest[best:]
    chunks.append(rest)
    return [
        item.make(chunk, f"{index}/{len(chunks)}", index == len(chunks))
        for index, chunk in enumerate(chunks, 1)
    ]


def pack_delivery(
    items: Sequence[DeliveryItem],
    render: Render,
    fits: Fits,
    *,
    parts: bool = False,
    force_first: bool = False,
    max_results: int = 1,
) -> tuple[list[PackedResult], list[DeliveryItem]]:
    """Pack ``items``, in order, into results that each fit, and return the
    results with the items left for later.

    ``render(views, more)`` builds a result, where ``more`` says something was
    left out; sizes are checked as if it were, so the final result fits too.

    Without ``parts`` one result is built. An item that does not fit waits,
    with every later item of its key, so one sender's updates keep their
    order; ``force_first`` admits the first item anyway, for a receiver with
    no other way to get it. With ``parts`` up to ``max_results`` results are
    built in strict order, and an item too long for a result of its own goes
    in numbered parts, one result each; packing never stops inside one.
    """

    if not parts:
        keys: list[str | None] = []
        views: list[dict[str, Any]] = []
        delivered: list[DeliveryItem] = []
        left: list[DeliveryItem] = []
        blocked: set[str] = set()
        for item in items:
            if item.key in blocked:
                left.append(item)
                continue
            candidate_keys, candidate = _with_view(keys, views, item)
            if fits(render(candidate, True)) or (force_first and not delivered):
                keys, views = candidate_keys, candidate
                delivered.append(item)
            else:
                left.append(item)
                blocked.add(item.key)
        return ([PackedResult(views, delivered)] if delivered else []), left
    results: list[PackedResult] = []
    queue = list(items)
    unsplittable: list[DeliveryItem] = []
    while queue and len(results) < max_results:
        keys, views, delivered = [], [], []
        while queue:
            candidate_keys, candidate = _with_view(keys, views, queue[0])
            if fits(render(candidate, True)):
                keys, views = candidate_keys, candidate
                delivered.append(queue.pop(0))
                continue
            if not delivered:
                item = queue.pop(0)
                split = _parts(item, render, fits)
                if not split:
                    unsplittable.append(item)
                    continue
                results.extend(PackedResult([view], []) for view in split[:-1])
                results.append(PackedResult([split[-1]], [item]))
            break
        if delivered:
            results.append(PackedResult(views, delivered))
    return results, [*unsplittable, *queue]


def _answer_retryable(turn: ChatTurn) -> bool:
    """Whether the operator can still retry this failed turn's final answer.

    The same condition ``prepare_resume`` accepts: the tools finished and
    only the answer is missing, so the turn is not over for good.
    """

    recovery = turn.request_snapshot.get("final_answer_recovery")
    attempts = recovery.get("attempts") if isinstance(recovery, dict) else None
    return (
        turn.status == ChatTurnStatus.FAILED
        and turn.final_message_id is None
        and isinstance(attempts, int)
        and not isinstance(attempts, bool)
        and attempts >= 2
    )


def _retracted(record: ChatSubagent) -> bool:
    """Whether the operator edited away the reply that delegated to it."""

    return isinstance(record.parent_request.get("_retracted"), dict)


def is_subagent_session(session: ChatSession) -> bool:
    return isinstance(session.metadata.get("subagent_id"), str)


def _bounded(text: str, limit: int = RESULT_CHARACTERS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _report_excerpt(text: str, limit: int = RESULT_CHARACTERS) -> str:
    """A child's final answer as its report, within ``limit``.

    A report cut silently reads as unfinished, and the parent asks the child
    to send it again; this keeps the opening and the conclusion and says how
    much is missing between them.
    """

    text = text.strip()
    if len(text) <= limit:
        return text
    tail = text[-REPORT_TAIL_CHARACTERS:].lstrip()

    def marker(omitted: int) -> str:
        return (
            f"\n\n[… {omitted} characters of this report were cut here to fit "
            "the report limit; the end of the report follows …]\n\n"
        )

    head = text[: limit - len(tail) - len(marker(len(text)))].rstrip()
    return head + marker(len(text) - len(head) - len(tail)) + tail


def _known_effort(value: Any) -> ReasoningEffort | None:
    """A reasoning level a provider model can be asked for, else None."""

    return cast(ReasoningEffort, value) if value in REASONING_EFFORTS else None


def _chosen_effort(value: Any) -> SubagentEffort | None:
    """The effort a setting chose for subagents, harness-only ``max`` included."""

    return cast(SubagentEffort, value) if value in SUBAGENT_EFFORTS else None


def _step_detail(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    for key in _DETAIL_ARGUMENTS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return _bounded(" ".join(value.split()), 120)
    return ""


def _step_error(entry: dict[str, Any]) -> str:
    """The reason a tool step failed, as its tool result recorded it."""

    persisted = entry.get("provider_result")
    if isinstance(persisted, str):
        try:
            persisted = json.loads(persisted)
        except (
            ValueError
        ):  # diagnostic-expected: plain-text results are reported as they are
            return _bounded(" ".join(persisted.split()), 300)
    if isinstance(persisted, dict):
        for key in ("detail", "error", "summary"):
            value = persisted.get(key)
            if isinstance(value, str) and value.strip():
                return _bounded(" ".join(value.split()), 300)
    summary = entry.get("result_summary")
    return _bounded(str(summary), 300) if summary else ""


# Interruptions Core continues by itself: a stop or restart of Core, a stop of
# the project runtime while Core kept running, and the first stall of a callback wait (``CALLBACK_STALL_CAUSE``).
_CORE_RESUMED_CAUSES = frozenset(
    {"core_shutdown", "core_restart", PROJECT_RUNTIME_STOP_CAUSE, CALLBACK_STALL_CAUSE}
)


def recoverable_after_core_restart(turn: ChatTurn) -> bool:
    """Whether Core owns automatic continuation of an interrupted turn."""

    if turn.status != ChatTurnStatus.INTERRUPTED:
        return False
    recovery = turn.request_snapshot.get("recovery")
    if not isinstance(recovery, dict) or (
        # An attempt that never activated the turn: Core stopped during it. The
        # turn reached no provider, so its pending retry still stands.
        recovery.get("auto_resume_attempted_at")
        and not recovery.get("automatic_retry_pending")
    ):
        return False
    if recovery.get("cause") not in _CORE_RESUMED_CAUSES and not (
        recovery.get("cause") is None
        and (turn.error or "").startswith(("Core stopped ", "Core restarted "))
    ):
        return False
    return not (
        recovery.get("unknown_tool_call_ids")
        or recovery.get("unknown_hook_execution_ids")
    )


def restart_recovery_pending(turn: ChatTurn) -> bool:
    """Whether a child turn still owns a live Core-restart recovery.

    Unlike ``recoverable_after_core_restart``, this intentionally ignores
    unresolved effect receipts. Those receipts delay continuation; they do
    not make the child round terminal while Core reconciles them.
    """

    if turn.status != ChatTurnStatus.INTERRUPTED:
        return False
    recovery = turn.request_snapshot.get("recovery")
    if not isinstance(recovery, dict) or recovery.get("required") is not True:
        return False
    return recovery.get("cause") in _CORE_RESUMED_CAUSES or (
        recovery.get("cause") is None
        and (turn.error or "").startswith(("Core stopped ", "Core restarted "))
    )


def core_resumes_interrupted_turn(turn: ChatTurn) -> bool:
    """Whether Core's recovery pass resumes this interrupted turn by itself.

    Unresolved effect receipts do not stop it: the pass records them as
    uncertain observations first. A turn Core did not interrupt, or whose
    automatic resume was already attempted, waits for the operator instead.
    """

    if not restart_recovery_pending(turn):
        return False
    recovery = turn.request_snapshot.get("recovery")
    return isinstance(recovery, dict) and not recovery.get("auto_resume_attempted_at")


# Compatibility for callers outside the lifecycle service.  Automatic recovery
# now covers both a graceful stop and a process restart.
safely_stopped_by_core = recoverable_after_core_restart


def _step_view(entry: dict[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {
        "step": entry.get("step"),
        "tool": str(entry.get("name") or ""),
        "status": str(entry.get("status") or ""),
    }
    detail = _step_detail(entry.get("arguments"))
    if detail:
        view["detail"] = detail
    return view


def _add_usage(first: ChatTokenUsage, second: ChatTokenUsage) -> ChatTokenUsage:
    return ChatTokenUsage(
        input_tokens=first.input_tokens + second.input_tokens,
        output_tokens=first.output_tokens + second.output_tokens,
        total_tokens=first.total_tokens + second.total_tokens,
        cached_input_tokens=first.cached_input_tokens + second.cached_input_tokens,
        cache_creation_input_tokens=first.cache_creation_input_tokens
        + second.cache_creation_input_tokens,
        cost_usd=combined_billed_cost(first, second),
    )


def _subtract_usage(first: ChatTokenUsage, second: ChatTokenUsage) -> ChatTokenUsage:
    """Remove one prematurely settled turn debit without going below zero."""

    if first == second:
        return ChatTokenUsage()
    return ChatTokenUsage(
        input_tokens=max(0, first.input_tokens - second.input_tokens),
        output_tokens=max(0, first.output_tokens - second.output_tokens),
        total_tokens=max(0, first.total_tokens - second.total_tokens),
        cached_input_tokens=max(
            0, first.cached_input_tokens - second.cached_input_tokens
        ),
        cache_creation_input_tokens=max(
            0,
            first.cache_creation_input_tokens - second.cache_creation_input_tokens,
        ),
        cost_usd=(
            round(max(0.0, first.cost_usd - (second.cost_usd or 0.0)), 12)
            if first.cost_usd is not None
            and (
                second.cost_usd is not None
                or not (
                    second.input_tokens or second.output_tokens or second.total_tokens
                )
            )
            else None
        ),
    )


def _message_view(message: ChatSubagentMessage) -> dict[str, Any]:
    view: dict[str, Any] = {"message_id": message.id, "content": message.content}
    if message.expects_reply:
        view["question"] = True
        view["awaiting_reply"] = message.awaiting_reply
    note = _parent_note(message)
    if note:
        view["note"] = note
    return view


def _parent_note(message: ChatSubagentMessage) -> str | None:
    """Why a subagent's question closed without an answer, told to the parent."""

    if not message.expects_reply or message.awaiting_reply or not message.note:
        return None
    return IDLE_QUESTION_NOTE if message.note == PARENT_IDLE_NOTE else message.note


def _step_line(label: str, step: dict[str, Any]) -> str:
    detail = f" {step['detail']}" if step.get("detail") else ""
    return f"{label}: {step.get('tool')}{detail} ({step.get('status')})"


def _failure_lines(view: dict[str, Any]) -> list[str]:
    """What went wrong in a finished round, one line per fact."""

    lines: list[str] = []
    last = view.get("last_step")
    if isinstance(last, dict) and view.get("status") not in {"running", "completed"}:
        lines.append(_step_line("Last step", last))
    for failure in view.get("tool_failures", []):
        lines.append(
            _step_line(f"Failed step {failure.get('step')}", failure)
            + f": {failure.get('error') or 'no detail recorded'}"
        )
    if view.get("tool_failures_total"):
        lines.append(f"{view['tool_failures_total']} tool steps failed in all.")
    for message in view.get("undelivered_messages", []):
        lines.append(
            "Your message was not delivered "
            f"({message.get('note') or 'no reason recorded'}): {message['content']}"
        )
    if view.get("undelivered_messages_total"):
        lines.append(
            f"{view['undelivered_messages_total']} of your messages were not "
            "delivered in all."
        )
    return lines


def _view_text(view: dict[str, Any]) -> str:
    """One subagent's update as plain text, for a harness prompt or steer."""

    lines = [
        f"- {view['name']} (subagent_id {view['subagent_id']}, {view['status']}"
        + (f", round {view['round']}" if view.get("round") else "")
        + ")"
    ]
    for message in view.get("messages", []):
        if message.get("awaiting_reply"):
            label = "Question, waiting for your reply via subagent.message"
        elif message.get("question"):
            label = "Question"
        else:
            label = "Message"
        lines.append(f"{label}: {message['content']}")
        if message.get("note"):
            lines.append(f"({message['note']})")
    if view.get("waiting_for") == "your_reply":
        lines.append("It is paused until you reply with subagent.message.")
    elif view.get("waiting_for") == "operator_approval":
        approval = view.get("approval") or {}
        lines.append(
            "It is waiting for the operator to approve "
            f"{approval.get('tool') or 'a tool call'}."
        )
    if "report" in view:
        if view.get("report") or not view.get("error"):
            lines.append(f"Report: {view.get('report') or 'No report was produced.'}")
        if view.get("error"):
            lines.append(f"Error: {view['error']}")
        lines.extend(_failure_lines(view))
    if view.get("messages_follow"):
        lines.append(
            f"{view['messages_follow']} more of its messages did not fit here; "
            "subagent.list returns them."
        )
    if view.get("report_follows"):
        lines.append("Its report did not fit here; subagent.list returns it.")
    return "\n  ".join(lines)


HARNESS_MORE_TEXT = (
    "More subagent updates did not fit here; subagent.list returns them."
)


def _updates_text(views: list[dict[str, Any]], more: bool) -> str:
    return "\n\n".join(
        [*(_view_text(view) for view in views), *([HARNESS_MORE_TEXT] if more else [])]
    )


def harness_text_fits(output: dict[str, Any]) -> bool:
    """Whether a harness prompt or steer update stays within its bound."""

    return (
        len(_updates_text(output["subagents"], bool(output.get("more"))))
        <= HARNESS_REPORT_CONTEXT_CHARACTERS
    )


def update_text(update: ParentUpdate) -> str:
    """A parent update as plain text for a harness.

    Packed to ``HARNESS_REPORT_CONTEXT_CHARACTERS`` already, so nothing it
    marks as received is cut here.
    """

    return _updates_text(update.views, bool(update.left or update.omitted))


def _count(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _has_message_part(view: dict[str, Any]) -> bool:
    return any("part" in message for message in view.get("messages", []))


def _parts_summary(result: PackedResult) -> str:
    """The summary of a Core step carrying one part of a long item."""

    for view in result.views:
        label = view.get("report_part")
        if isinstance(label, str):
            return f"Part {label} of a subagent report"
        for message in view.get("messages", [view]):
            label = message.get("part")
            if isinstance(label, str):
                return f"Part {label} of a message"
    return ""


def _update_of(items: Iterable[DeliveryItem]) -> ParentUpdate:
    update = ParentUpdate()
    for item in items:
        if isinstance(item.source, ChatSubagentMessage):
            update.messages.append(item.source)
        elif isinstance(item.source, ChatSubagent):
            update.records.append(item.source)
    return update


class _Unread:
    """Marks an argument the caller did not read."""


_UNREAD = _Unread()


class SubagentService:
    """Start, observe, message, stop and deliver provider-chat subagents."""

    def __init__(self, store: NebulaStore, chat: ChatService):
        self.store = store
        self.chat = chat
        self.harness_runtime: HarnessRuntimeService | None = None
        # Replaced on every settle so each harness wait wakes once per change.
        self._changed = asyncio.Event()
        # Parent conversations inside a harness subagent.wait: the wait returns
        # updates itself, so they are not steered into the turn as well.
        self._harness_waits: dict[str, int] = {}
        self._steer_locks: dict[str, asyncio.Lock] = {}
        # One start at a time per parent conversation: the idempotency and
        # sibling-limit checks read state that the start's own write changes,
        # and the start awaits in between (store, plans, harness sessions).
        self._start_locks: dict[str, asyncio.Lock] = {}
        # Waiting turns a delivery is resuming right now (see
        # _resume_waiting_turn).
        self._resuming_turns: set[str] = set()
        # Step counts and last steps of finished rounds, which never change.
        self._finished_steps: OrderedDict[
            tuple[str, str, str], tuple[int, list[dict[str, Any]]]
        ] = OrderedDict()
        # Subagents being stopped, with the reason their report gives. A round
        # never starts for one, and its stopped round records the reason.
        self._stopping: dict[str, str | None] = {}
        # Parent conversations whose subagents are being stopped together, with
        # how many such stops run: each parent is delivered to once, at the end.
        self._held_deliveries: dict[str, int] = {}
        # Terminal children a restart pass of this process repaired, with the
        # revision it left: a later pass skips them while they are unchanged.
        self._restart_repaired: dict[str, int] = {}
        # Child turn -> (subagent, parent goal) for charging usage as it
        # accrues. A settle rereads the parent turn, so a stale entry can only
        # delay a debit, never lose one.
        self._child_goals: dict[str, tuple[str, str | None]] = {}
        self._background: set[asyncio.Task[Any]] = set()
        # Set by the harness runtime: add text to the running harness turn of
        # a chat. Returns whether the harness took it.
        self.harness_steer: Callable[[str, str], Awaitable[bool]] | None = None

    def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def bind_harness_runtime(self, runtime: HarnessRuntimeService) -> None:
        self.harness_runtime = runtime

    async def depth(self, session: ChatSession) -> int:
        """Count durable supervisor links; a corrupt cycle never grants delegation."""

        depth = 0
        seen: set[str] = set()
        while is_subagent_session(session):
            if session.id in seen or not session.parent_session_id:
                raise ConflictError("subagent parent chain is invalid")
            seen.add(session.id)
            depth += 1
            session = await self.store.get(ChatSession, session.parent_session_id)
        return depth

    # -- queries -----------------------------------------------------------

    async def for_session(self, parent_session_id: str) -> list[ChatSubagent]:
        with self.store.database.read_only():
            records = await self.store.find_entities(
                ChatSubagent, {"parent_session_id": parent_session_id}
            )
        return sorted(records, key=lambda item: (item.started_at, item.id))

    async def descendants_for_session(self, session_id: str) -> list[ChatSubagent]:
        """Find all descendants, including those below a completed supervisor."""

        records: list[ChatSubagent] = []
        pending = [session_id]
        seen = {session_id}
        while pending:
            for record in await self.for_session(pending.pop()):
                if record.child_session_id in seen:
                    raise ConflictError("subagent descendant chain is invalid")
                seen.add(record.child_session_id)
                records.append(record)
                pending.append(record.child_session_id)
        return records

    async def get(self, subagent_id: str) -> ChatSubagent:
        return await self.store.get(ChatSubagent, subagent_id)

    async def _for_child_session(self, session: ChatSession) -> ChatSubagent | None:
        subagent_id = session.metadata.get("subagent_id")
        if not isinstance(subagent_id, str):
            return None
        try:
            return await self.get(subagent_id)
        except NotFoundError:  # diagnostic-expected: stale subagent reference means the session is not a live child
            return None

    async def _child_turn(self, record: ChatSubagent) -> ChatTurn | None:
        if not record.child_turn_id:
            return None
        try:
            return await self.store.get(ChatTurn, record.child_turn_id)
        except NotFoundError:  # diagnostic-expected: child turn not created or deleted; callers use the record alone
            return None

    async def _owned(self, parent_session_id: str, subagent_id: str) -> ChatSubagent:
        try:
            record = await self.get(subagent_id)
        except NotFoundError as exc:
            raise refused_before_execution(
                InvalidToolArguments(f"unknown subagent id {subagent_id!r}")
            ) from exc
        if record.parent_session_id != parent_session_id:
            raise refused_before_execution(
                InvalidToolArguments(f"unknown subagent id {subagent_id!r}")
            )
        return record

    @staticmethod
    def active(records: Iterable[ChatSubagent]) -> list[ChatSubagent]:
        return [
            item
            for item in records
            if item.status not in CHAT_SUBAGENT_TERMINAL_STATUSES
        ]

    async def messages_for(
        self,
        subagent_id: str | Sequence[str],
        direction: ChatSubagentMessageDirection | None = None,
        status: ChatSubagentMessageStatus | None = None,
        *,
        awaiting_or_pending: bool = False,
    ) -> list[ChatSubagentMessage]:
        ids = [subagent_id] if isinstance(subagent_id, str) else list(subagent_id)
        messages: list[ChatSubagentMessage] = []
        for offset in range(0, len(ids), 400):
            messages.extend(
                await self.store.subagent_messages(
                    ids[offset : offset + 400],
                    direction=direction.value if direction is not None else None,
                    status=status.value if status is not None else None,
                    awaiting_or_pending=awaiting_or_pending,
                )
            )
            if awaiting_or_pending and messages:
                break
        return messages

    async def open_question(self, subagent_id: str) -> ChatSubagentMessage | None:
        for message in reversed(
            (
                await self.messages_for(
                    subagent_id, ChatSubagentMessageDirection.TO_PARENT
                )
            )
        ):
            if message.awaiting_reply:
                return message
        return None

    def _reported(self, record: ChatSubagent) -> bool:
        """Whether the parent model already received this round's report."""

        if record.reported_at is not None:
            return True
        # A provider parent reads a posted result from its history. Records
        # from before reported_at covered provider parents have only the post.
        return (
            record.parent_backend == ChatBackend.PROVIDER
            and record.result_message_id is not None
        )

    @staticmethod
    def _finished_steps_key(record: ChatSubagent) -> tuple[str, str, str] | None:
        """The step cache key of a finished round, None while it may change."""

        # An interrupted round may still be recovering, and so still working.
        if (
            not record.child_turn_id
            or record.status not in CHAT_SUBAGENT_TERMINAL_STATUSES
            or record.status == ChatSubagentStatus.INTERRUPTED
        ):
            return None
        return (
            record.child_turn_id,
            record.status.value,
            record.finished_at.isoformat() if record.finished_at else "",
        )

    def _cached_steps(
        self, record: ChatSubagent
    ) -> tuple[int, list[dict[str, Any]]] | None:
        key = self._finished_steps_key(record)
        if key is None or key not in self._finished_steps:
            return None
        self._finished_steps.move_to_end(key)
        return self._finished_steps[key]

    async def _steps_from_tail(
        self,
        record: ChatSubagent,
        turn: ChatTurn | None,
        tail: tuple[int, list[dict[str, Any]]] | None,
        child_turn: ChatTurn | None | _Unread = _UNREAD,
    ) -> tuple[int, list[dict[str, Any]]]:
        """``_steps`` once the end of the round's ledger has been read.

        ``child_turn`` is the round's turn when the caller already read it.
        """

        if tail is None:
            # No ledger rows: a turn from before the ledger keeps its steps
            # on itself, and a turn without tool steps has none.
            if turn is None:
                turn = (
                    (await self._child_turn(record))
                    if isinstance(child_turn, _Unread)
                    else child_turn
                )
            history = (
                (await self.chat._turn_history(turn))
                # With no ledger rows, a turn that kept no steps has none.
                if turn is not None and turn.tool_history
                else []
            )
            tail = (turn.next_step if turn is not None else 0, history[-RECENT_STEPS:])
        elif turn is not None:
            tail = (turn.next_step, tail[1])
        key = self._finished_steps_key(record)
        if key is not None:
            self._finished_steps[key] = tail
            while len(self._finished_steps) > FINISHED_STEP_CACHE:
                self._finished_steps.popitem(last=False)
        return tail

    async def _steps(
        self, record: ChatSubagent, turn: ChatTurn | None = None
    ) -> tuple[int, list[dict[str, Any]]]:
        """The current round's step count and its last ``RECENT_STEPS`` steps.

        Read from the end of the ledger, never the whole history: the list
        polls this for every subagent the conversation ever had. A finished
        round's steps do not change, so they are kept once read.
        """

        if not record.child_turn_id:
            return 0, []
        cached = self._cached_steps(record)
        if cached is not None:
            return cached
        tail = await self.chat.turn_ledger.tail(record.child_turn_id, RECENT_STEPS)
        return await self._steps_from_tail(record, turn, tail)

    @staticmethod
    def _overlays_child_turn(record: ChatSubagent) -> bool:
        """Whether the view reads the child turn: a running or interrupted round."""

        return record.status in {
            ChatSubagentStatus.RUNNING,
            ChatSubagentStatus.INTERRUPTED,
        }

    @staticmethod
    def _shows_approval_and_question(
        record: ChatSubagent, turn: ChatTurn | None
    ) -> bool:
        return record.status == ChatSubagentStatus.RUNNING and turn is not None

    @staticmethod
    def _waiting_approval_id(record: ChatSubagent, turn: ChatTurn | None) -> str | None:
        if (
            SubagentService._shows_approval_and_question(record, turn)
            and turn is not None
            and turn.status == ChatTurnStatus.WAITING_APPROVAL
            and turn.approval_id
        ):
            return turn.approval_id
        return None

    @staticmethod
    def _open_question_of(
        messages: Iterable[ChatSubagentMessage],
    ) -> ChatSubagentMessage | None:
        for message in reversed(list(messages)):
            if message.awaiting_reply:
                return message
        return None

    async def _pending_approval(self, approval_id: str) -> Approval | None:
        try:
            return await self.store.get(Approval, approval_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: approval deleted; the view reports it as pending
            return None

    async def view(self, record: ChatSubagent) -> dict[str, Any]:
        """Return the operator-facing state, overlaying the live child turn.

        Only a running or interrupted round reads its child turn; a finished
        one is described by the record and the end of its ledger.
        """

        turn = (
            (await self._child_turn(record))
            if self._overlays_child_turn(record)
            else None
        )
        steps = await self._steps(record, turn)
        approval_id = self._waiting_approval_id(record, turn)
        approval = (
            (await self._pending_approval(approval_id))
            if approval_id is not None
            else None
        )
        question = (
            (await self.open_question(record.id))
            if self._shows_approval_and_question(record, turn)
            else None
        )
        child: ChatSession | None = None
        if record.model is None:
            # Records from before children could run on another model.
            try:
                child = await self.store.get(ChatSession, record.child_session_id)
            except NotFoundError:  # diagnostic-expected: child conversation deleted; the view omits its model
                child = None
        return self._render_view(record, turn, steps, approval, question, child)

    async def views(self, records: Sequence[ChatSubagent]) -> list[dict[str, Any]]:
        """``view`` of each record, with what they need read in a few queries.

        The subagent rail polls a conversation's whole list while a response
        runs; reading each record's child turn, ledger tail, approval, question
        and child conversation separately cost several transactions per
        subagent. The views are the ones ``view`` returns for the same data.
        """

        live = [
            record
            for record in records
            if self._overlays_child_turn(record) and record.child_turn_id
        ]
        turns = await self.store.get_many(
            ChatTurn, [str(record.child_turn_id) for record in live]
        )

        def turn_of(record: ChatSubagent) -> ChatTurn | None:
            if not self._overlays_child_turn(record) or not record.child_turn_id:
                return None
            return turns.get(record.child_turn_id)

        steps: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        unread: list[ChatSubagent] = []
        for record in records:
            if not record.child_turn_id:
                steps[record.id] = (0, [])
                continue
            cached = self._cached_steps(record)
            if cached is not None:
                steps[record.id] = cached
            else:
                unread.append(record)
        tails = await self.chat.turn_ledger.tails(
            [str(record.child_turn_id) for record in unread], RECENT_STEPS
        )
        # A round with no ledger rows is described by its turn.
        turns.update(
            await self.store.get_many(
                ChatTurn,
                [
                    str(record.child_turn_id)
                    for record in unread
                    if record.child_turn_id not in tails
                    and record.child_turn_id not in turns
                ],
            )
        )
        for record in unread:
            steps[record.id] = await self._steps_from_tail(
                record,
                turn_of(record),
                tails.get(str(record.child_turn_id)),
                turns.get(str(record.child_turn_id)),
            )

        approvals = await self.store.get_many(
            Approval,
            [
                approval_id
                for record in records
                if (approval_id := self._waiting_approval_id(record, turn_of(record)))
                is not None
            ],
        )
        asking = [
            record.id
            for record in records
            if self._shows_approval_and_question(record, turn_of(record))
        ]
        messages: dict[str, list[ChatSubagentMessage]] = {}
        for message in await self.messages_for(
            asking, ChatSubagentMessageDirection.TO_PARENT
        ):
            messages.setdefault(message.subagent_id, []).append(message)
        children = await self.store.get_many(
            ChatSession,
            [record.child_session_id for record in records if record.model is None],
        )
        views: list[dict[str, Any]] = []
        for record in records:
            turn = turn_of(record)
            approval_id = self._waiting_approval_id(record, turn)
            views.append(
                self._render_view(
                    record,
                    turn,
                    steps[record.id],
                    approvals.get(approval_id) if approval_id is not None else None,
                    self._open_question_of(messages.get(record.id, ()))
                    if self._shows_approval_and_question(record, turn)
                    else None,
                    children.get(record.child_session_id)
                    if record.model is None
                    else None,
                )
            )
        return views

    async def listing_version(self, parent_session_id: str) -> str | None:
        """A validator for this conversation's list, read without the records.

        Only a list whose every subagent finished (not interrupted) with a
        recorded model has one: its views follow from the records alone, so
        the same record revisions give the same list. Anything still running
        changes its elapsed time on every read, and returns None.
        """

        versions = await self.store.find_entity_versions(
            ChatSubagent,
            {"parent_session_id": parent_session_id},
            ("status", "model"),
        )
        settled = {
            status.value
            for status in CHAT_SUBAGENT_TERMINAL_STATUSES
            if status != ChatSubagentStatus.INTERRUPTED
        }
        if any(
            status not in settled or model is None for _, _, (status, model) in versions
        ):
            return None
        digest = hashlib.sha256(
            json.dumps(
                [parent_session_id, sorted([item[0], item[1]] for item in versions)],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:32]
        return f'"subagents-v-{digest}"'

    @staticmethod
    def _render_view(
        record: ChatSubagent,
        turn: ChatTurn | None,
        step_tail: tuple[int, list[dict[str, Any]]],
        pending: Approval | None,
        open_question: ChatSubagentMessage | None,
        child: ChatSession | None,
    ) -> dict[str, Any]:
        step_count, steps = step_tail
        recent = [
            {
                "tool": str(entry.get("name") or ""),
                "detail": _step_detail(entry.get("arguments")),
                "status": str(entry.get("status") or ""),
            }
            for entry in steps
        ]
        recovering = turn is not None and restart_recovery_pending(turn)
        state = "recovering" if recovering else record.status.value
        approval: dict[str, Any] | None = None
        question: dict[str, Any] | None = None
        if record.status == ChatSubagentStatus.RUNNING and turn is not None:
            if turn.status == ChatTurnStatus.WAITING_APPROVAL and turn.approval_id:
                state = "waiting_approval"
                pending_entry = steps[-1] if steps else {}
                approval = {
                    "id": turn.approval_id,
                    "status": pending.status.value if pending else "pending",
                    "tool": str(pending_entry.get("name") or ""),
                    "detail": _step_detail(pending_entry.get("arguments")),
                    "risk_class": pending.risk_class.value if pending else None,
                    "rationale": pending.policy_rationale if pending else None,
                }
            if open_question is not None:
                question = {"id": open_question.id, "content": open_question.content}
        usage = (
            _add_usage(record.usage, turn.usage)
            if turn is not None and record.status == ChatSubagentStatus.RUNNING
            else record.usage
        )
        finished = record.finished_at or utc_now()
        provider_profile_id, model = record.provider_profile_id, record.model
        if model is None and child is not None:
            # Records from before children could run on another model.
            provider_profile_id, model = child.provider_profile_id, child.model
        return {
            "id": record.id,
            "name": record.name,
            "task": record.task,
            "goal": (
                {
                    **record.goal.model_dump(mode="json"),
                    "status": "active" if recovering else subagent_goal_state(record),
                }
                if record.goal is not None
                else None
            ),
            "status": state,
            "parent_session_id": record.parent_session_id,
            "parent_turn_id": record.parent_turn_id,
            "parent_backend": record.parent_backend.value,
            "provider_profile_id": provider_profile_id,
            "harness_profile_id": record.harness_profile_id,
            "model": model,
            "reasoning_effort": record.reasoning_effort,
            "capabilities": record.parent_request.get("capabilities"),
            "child_session_id": record.child_session_id,
            "child_turn_id": record.child_turn_id,
            "rounds": record.rounds,
            "step_count": step_count,
            "recent_steps": recent,
            "approval": approval,
            "question": question,
            "usage": usage.model_dump(mode="json"),
            "started_at": record.started_at.isoformat(),
            "finished_at": record.finished_at.isoformat()
            if record.finished_at and not recovering
            else None,
            "elapsed_seconds": max(0.0, (finished - record.started_at).total_seconds()),
            "result": "" if recovering else record.result,
            "error": (
                turn.error
                if state == "recovering" and turn is not None
                else record.error
            ),
            "result_message_id": record.result_message_id,
        }

    async def available_capabilities(
        self,
        parent_turn_id: str,
        *,
        category: str | None = None,
        cursor: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Names a supervisor can use without guessing project IDs or paths."""

        turn = await self.store.get(ChatTurn, parent_turn_id)
        session = await self.store.get(ChatSession, turn.session_id)
        depth = await self.depth(session)
        if depth >= SUBAGENT_DEPTH_CEILING:
            raise refused_before_execution(
                InvalidToolArguments("subagent delegation depth is exhausted")
            )
        snapshot = await resolve_request_snapshot(
            self.store, turn.request_snapshot, session_id=turn.session_id
        )
        if depth and not snapshot.get("allow_subagents"):
            raise refused_before_execution(
                InvalidToolArguments("this child was not assigned subagents")
            )
        model_request = snapshot.get("model_request") or {}
        model_tools = model_request.get("tools") or []
        command_snapshot = snapshot.get("command_runtime_snapshot") or {}
        names = set(snapshot.get("available_tool_names") or [])
        names.update(
            {
                str(item.get("name"))
                for item in model_tools
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
        )
        names.update(
            item
            for item in command_snapshot.get("tool_names", [])
            if isinstance(item, str)
        )
        catalog = snapshot.get("tool_catalog") or {}
        names.update(
            item for item in catalog.get("deferred", []) if isinstance(item, str)
        )
        names -= SUBAGENT_TOOL_NAMES | {"finish_response", "tool_catalog.call"}
        engagement = await self.store.get(Engagement, session.engagement_id)
        scope = (
            (await self.store.get(ScopePolicy, engagement.scope_policy_id))
            if engagement.scope_policy_id
            else ScopePolicy(engagement_id=engagement.id)
        )
        mcp_profiles = await catalog_mcp_profiles(
            self.store,
            bypass_permissions=scope.bypass_permissions,
            engagement_id=session.engagement_id,
        )
        selected_mcp_ids = set(snapshot.get("mcp_server_ids") or [])
        names.update(
            mcp_tool_runtime_name(profile.id, tool.name)
            for profile in mcp_profiles
            for tool in usable_mcp_tools(
                profile, bypass_permissions=scope.bypass_permissions
            )
        )
        command_tools: list[str] = []
        command_runtime_unavailable: str | None = None
        if self.chat.automation_tool_platform is not None:
            from .automation_runtime import AutomationRuntimeUnavailable

            try:
                command_tools = sorted(
                    (
                        await self.chat.automation_tool_platform.chat_components(
                            engagement_id=session.engagement_id
                        )
                    ).specs
                )
            except AutomationRuntimeUnavailable as exc:
                # diagnostic-expected: an unprepared runtime is omitted from the child catalog.
                # A configured runtime that has not been prepared is not a
                # usable child capability yet. The catalog says why, so a
                # supervisor does not start children that expect commands;
                # the session build records the diagnostic, not this read.
                command_runtime_unavailable = await self.chat.automation_tool_platform.command_runtime_unavailable_detail(
                    session.engagement_id, exc
                )
        names.update(command_tools)
        names.update({"notes.write", "conversation.search"})
        from .chat import ChatConfigurationError

        workspace: Path | None = None
        try:
            workspace = await resolve_workspace(
                self.chat.workspace_resolver, session.engagement_id
            )
        except (
            ChatConfigurationError,
            OSError,
        ):  # diagnostic-expected: a missing project workspace leaves skill discovery empty while other capabilities remain available
            skills = []
        else:
            skills = discover_skills(
                native_skill_roots(workspace, self.chat.managed_skill_root)
            )
        hooks = discover_native_hooks(workspace) if workspace is not None else []
        selected_setting = snapshot.get("provider_subagent")
        harness_child = isinstance(selected_setting, dict) and bool(
            selected_setting.get("harness_profile_id")
        )
        catalog = {
            "tool_names": sorted(names),
            **(
                {"runtime": "harness", "model": selected_setting.get("model")}
                if harness_child and isinstance(selected_setting, dict)
                else {}
            ),
            "mcp_servers": [
                {
                    "id": item.id,
                    "name": item.name,
                    "selected": item.id in selected_mcp_ids,
                }
                for item in mcp_profiles
            ],
            "skills": [{"name": item.name, "path": item.path} for item in skills],
            "knowledge": {
                "ready": (await self.chat._has_ready_knowledge(session.engagement_id)),
                "selected": bool(snapshot.get("knowledge_enabled")),
            },
            "command_runtime": {
                "available": bool(command_tools),
                "selected": bool(
                    snapshot.get("include_oci_tools")
                    or (snapshot.get("command_runtime_snapshot") or {}).get(
                        "tool_names"
                    )
                ),
                "tool_names": command_tools,
                **(
                    {"unavailable_reason": command_runtime_unavailable}
                    if command_runtime_unavailable is not None
                    else {}
                ),
            },
            "subagents": {
                "available": bool(
                    snapshot.get("provider_subagent") or snapshot.get("allow_subagents")
                )
                and depth < SUBAGENT_DEPTH_CEILING,
                "can_start": bool(
                    snapshot.get("provider_subagent") or snapshot.get("allow_subagents")
                )
                and depth < SUBAGENT_DEPTH_CEILING,
                "child_delegation_available": depth + 1 < SUBAGENT_DEPTH_CEILING,
                "selected": bool(
                    snapshot.get("provider_subagent")
                    if turn.backend == ChatBackend.HARNESS
                    else snapshot.get("allow_subagents")
                ),
                "depth": depth,
                "max_depth": SUBAGENT_DEPTH_CEILING,
            },
            "hooks": [
                {
                    "id": item.id,
                    "name": item.manifest.name,
                    "events": item.manifest.events,
                    "side_effects": item.manifest.side_effects,
                    "failure_policy": item.manifest.failure_policy,
                }
                for item in hooks
            ],
        }
        return _page_capabilities(
            catalog, category=category, cursor=cursor, limit=limit
        )

    async def _header(self, record: ChatSubagent) -> dict[str, Any]:
        """What the parent model sees of one subagent besides its news."""

        payload: dict[str, Any] = {
            "subagent_id": record.id,
            "name": record.name,
            "status": record.status.value,
        }
        if record.rounds > 1:
            payload["round"] = record.rounds
        if record.goal is not None:
            payload["goal_status"] = subagent_goal_state(record)
        if record.status != ChatSubagentStatus.RUNNING:
            payload["steps"] = (await self._steps(record))[0]
            return payload
        turn = await self._child_turn(record)
        steps, recent = await self._steps(record, turn)
        payload["steps"] = steps
        question = await self.open_question(record.id)
        if question is not None:
            payload["waiting_for"] = "your_reply"
            payload["question_id"] = question.id
        elif (
            turn is not None
            and turn.status == ChatTurnStatus.WAITING_APPROVAL
            and recent
        ):
            payload["waiting_for"] = "operator_approval"
            payload["approval"] = {
                key: value
                for key, value in _step_view(recent[-1]).items()
                if key in {"tool", "detail"}
            }
        if recent:
            payload["last_step"] = _step_view(recent[-1])
        return payload

    async def _report_details(self, record: ChatSubagent) -> dict[str, Any]:
        """What a finished round's report carries besides its text.

        Failed steps and unread messages are kept newest first while they fit
        ``REPORT_DETAIL_BYTES``; the totals count the rest.
        """

        turn = await self._child_turn(record)
        history = (
            list((await self.chat._turn_history(turn))) if turn is not None else []
        )
        from .domain import NativeHookExecution

        details: dict[str, Any] = {
            "error": record.error,
            "lifecycle_hooks": [
                {
                    "execution_id": item.id,
                    "hook_id": item.hook_id,
                    "event": item.event_name,
                    "status": item.status,
                }
                for item in (
                    await self.store.list_session_entities(
                        NativeHookExecution, record.child_session_id
                    )
                )
                if turn is not None and item.chat_turn_id == turn.id
            ],
        }
        if history and record.status != ChatSubagentStatus.COMPLETED:
            details["last_step"] = _step_view(history[-1])
        failures = [
            {**_step_view(entry), "error": _step_error(entry)}
            for entry in history
            if entry.get("status") in _FAILED_STEP_STATUSES
        ]
        round_started = turn.created_at if turn is not None else record.started_at
        undelivered = [
            {
                "message_id": item.id,
                "content": _bounded(item.content, 500),
                "note": item.note,
            }
            for item in (
                await self.messages_for(
                    record.id,
                    ChatSubagentMessageDirection.TO_CHILD,
                    ChatSubagentMessageStatus.UNDELIVERED,
                )
            )
            if item.created_at >= round_started
        ]
        for key, found, limit in (
            ("tool_failures", failures, REPORTED_TOOL_FAILURES),
            ("undelivered_messages", undelivered, len(undelivered)),
        ):
            kept: list[dict[str, Any]] = []
            for entry in reversed(found[-limit:] if limit else []):
                if (
                    model_result_bytes({**details, key: [entry, *kept]})
                    > REPORT_DETAIL_BYTES
                ):
                    break
                kept.insert(0, entry)
            if kept:
                details[key] = kept
            if len(kept) < len(found):
                details[f"{key}_total"] = len(found)
        return details

    @staticmethod
    def _message_item(
        header: dict[str, Any], message: ChatSubagentMessage
    ) -> DeliveryItem:
        base = _message_view(message)

        def make(text: str, part: str | None, last: bool) -> dict[str, Any]:
            del last
            view = {**base, "content": text, **({"part": part} if part else {})}
            return {**header, "messages": [view]}

        return DeliveryItem(
            key=header["subagent_id"],
            merge_key=header["subagent_id"],
            text=message.content,
            make=make,
            source=message,
        )

    async def _report_item(
        self, header: dict[str, Any], record: ChatSubagent
    ) -> DeliveryItem:
        details = await self._report_details(record)

        def make(text: str, part: str | None, last: bool) -> dict[str, Any]:
            view = {**header, "report": text if part else (text or None)}
            if part:
                view["report_part"] = part
            if last:
                view.update(details)
            return view

        return DeliveryItem(
            key=header["subagent_id"],
            merge_key=header["subagent_id"],
            text=_report_body(record),
            make=make,
            source=record,
        )

    async def _news(
        self, records: Iterable[ChatSubagent], *, everyone: bool
    ) -> list[tuple[ChatSubagent, dict[str, Any], list[DeliveryItem]]]:
        """Each subagent with what the parent has not received: messages it
        has not read and a finished round's report, in that order.

        ``everyone`` keeps subagents without news too. Those with news come
        first, then running ones, then finished ones.
        """

        # A retracted delegation no longer sends news into the parent chat.
        visible = [record for record in records if not _retracted(record)]
        entries: list[tuple[ChatSubagent, dict[str, Any], list[DeliveryItem]]] = []
        pending_by_subagent: dict[str, list[ChatSubagentMessage]] = {}
        for message in await self.messages_for(
            [record.id for record in visible],
            ChatSubagentMessageDirection.TO_PARENT,
            ChatSubagentMessageStatus.PENDING,
        ):
            pending_by_subagent.setdefault(message.subagent_id, []).append(message)
        for record in visible:
            pending = pending_by_subagent.get(record.id, [])
            unreported = (
                record.status in CHAT_SUBAGENT_TERMINAL_STATUSES
                and not self._reported(record)
            )
            if not (everyone or pending or unreported):
                continue
            header = await self._header(record)
            items = [self._message_item(header, message) for message in pending]
            if unreported:
                items.append((await self._report_item(header, record)))
            entries.append((record, header, items))
        return sorted(
            entries,
            key=lambda entry: (
                0
                if entry[2]
                else 1
                if entry[0].status == ChatSubagentStatus.RUNNING
                else 2
            ),
        )

    async def _parent_update(
        self,
        records: Iterable[ChatSubagent],
        *,
        everyone: bool,
        render: Render,
        fits: Fits,
        force_first: bool = False,
    ) -> ParentUpdate:
        """What ``records`` have for the parent, packed into one result.

        Only news travels in full; what does not fit is flagged on its
        subagent (``report_follows``, ``messages_follow``) and waits. With
        ``everyone`` the subagents without news follow as far as there is
        room; a finished one says its report was received earlier.
        """

        entries = await self._news(records, everyone=everyone)
        results, _ = pack_delivery(
            [item for _, _, items in entries for item in items],
            render,
            fits,
            force_first=force_first,
        )
        delivered = list(results[0].delivered) if results else []

        def news_views(done: set[int]) -> list[dict[str, Any]]:
            views: list[dict[str, Any]] = []
            for record, header, items in entries:
                if not items:
                    continue
                view = dict(header)
                for item in items:
                    if id(item) in done:
                        view = _merge_view(view, item.view())
                waiting = [item for item in items if id(item) not in done]
                messages = sum(1 for item in waiting if item.source is not record)
                if messages:
                    view["messages_follow"] = messages
                if any(item.source is record for item in waiting):
                    view["report_follows"] = True
                if len(waiting) < len(items) or everyone:
                    views.append(view)
            return views

        # The flags cost a few bytes the packing did not see; give back the
        # latest item until they fit as well.
        views = news_views({id(item) for item in delivered})
        while (
            delivered
            and not fits(render(views, True))
            and not (force_first and len(delivered) == 1)
        ):
            delivered.pop()
            views = news_views({id(item) for item in delivered})
        omitted = 0
        for record, header, items in entries:
            if items:
                continue
            view = dict(header)
            if record.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
                view["report_received_earlier"] = True
            if fits(render([*views, view], True)):
                views.append(view)
            else:
                omitted += 1
        left = sum(len(items) for _, _, items in entries) - len(delivered)
        return ParentUpdate(
            views=views,
            messages=[
                item.source
                for item in delivered
                if isinstance(item.source, ChatSubagentMessage)
            ],
            records=[
                item.source
                for item in delivered
                if isinstance(item.source, ChatSubagent)
            ],
            output=render(views, bool(left or omitted)),
            left=left,
            omitted=omitted,
        )

    @staticmethod
    def _more_note(harness: bool) -> str:
        return (
            "Some updates did not fit in this result (report_follows, "
            "messages_follow, or subagents not listed); "
            + (
                "call subagent.list to receive them."
                if harness
                else "Core delivers them before your next step."
            )
        )

    async def pending_update(self, parent_session_id: str) -> ParentUpdate:
        """News a harness parent has not received, packed for its prompt or a
        steer (``update_text``)."""

        return await self._parent_update(
            (await self.for_session(parent_session_id)),
            everyone=False,
            render=lambda views, more: {"subagents": views, "more": more},
            fits=harness_text_fits,
            force_first=True,
        )

    async def with_harness_updates(
        self, parent_session_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        """``result`` of a harness subagent call, carrying the news the harness
        has not received as far as the result has room; those are marked."""

        def render(views: list[dict[str, Any]], more: bool) -> dict[str, Any]:
            return {
                **result,
                **({"updates": views} if views else {}),
                **({"more_updates": self._more_note(True)} if more else {}),
            }

        update = await self._parent_update(
            (await self.for_session(parent_session_id)),
            everyone=False,
            render=render,
            fits=harness_result_fits,
        )
        (await self.mark_delivered(update))
        return update.output

    async def mark_delivered(self, update: ParentUpdate) -> None:
        (
            await self._mark_messages(
                update.messages, ChatSubagentMessageStatus.DELIVERED
            )
        )
        (await self.mark_reported(item.id for item in update.records))

    async def mark_ids_delivered(
        self, *, report_ids: Iterable[str], message_ids: Iterable[str]
    ) -> None:
        """Record that a harness received the reports and messages its prompt
        carried, once the vendor accepted that prompt."""

        messages: list[ChatSubagentMessage] = []
        for message_id in dict.fromkeys(message_ids):
            try:
                messages.append((await self.store.get(ChatSubagentMessage, message_id)))
            except (
                NotFoundError
            ):  # diagnostic-expected: message deleted with its conversation
                continue
        (await self._mark_messages(messages, ChatSubagentMessageStatus.DELIVERED))
        (await self.mark_reported(report_ids))

    async def _mark_messages(
        self,
        messages: Iterable[ChatSubagentMessage],
        status: ChatSubagentMessageStatus,
        note: str | None = None,
    ) -> None:
        now = utc_now()
        for message in messages:
            for _ in range(3):
                try:
                    latest = await self.store.get(ChatSubagentMessage, message.id)
                except (
                    NotFoundError
                ):  # diagnostic-expected: message deleted with its conversation
                    break
                if latest.status != ChatSubagentMessageStatus.PENDING:
                    break
                try:
                    (
                        await self.store.update(
                            ChatSubagentMessage,
                            latest.id,
                            {
                                "status": status,
                                **(
                                    {"delivered_at": now}
                                    if status == ChatSubagentMessageStatus.DELIVERED
                                    else {}
                                ),
                                **({"note": _bounded(note, 1_000)} if note else {}),
                            },
                            expected_revision=latest.revision,
                        )
                    )
                    break
                except ConflictError:  # diagnostic-expected: a concurrent post or close won; reread and retry
                    continue

    async def _add_message(
        self,
        record: ChatSubagent,
        direction: ChatSubagentMessageDirection,
        content: str,
        *,
        expects_reply: bool = False,
        idempotency_key: str | None = None,
    ) -> ChatSubagentMessage:
        return await self.store.create(
            ChatSubagentMessage(
                engagement_id=record.engagement_id,
                subagent_id=record.id,
                parent_session_id=record.parent_session_id,
                direction=direction,
                content=_bounded(content, MESSAGE_CHARACTERS),
                expects_reply=expects_reply,
                awaiting_reply=expects_reply,
                idempotency_key=idempotency_key,
            )
        )

    async def _existing_message(
        self, record: ChatSubagent, idempotency_key: str | None
    ) -> ChatSubagentMessage | None:
        if not idempotency_key:
            return None
        found = await self.store.find_entities(
            ChatSubagentMessage,
            {"subagent_id": record.id, "idempotency_key": idempotency_key},
        )
        return found[0] if found else None

    async def _close_question(
        self, message: ChatSubagentMessage, note: str | None
    ) -> None:
        for _ in range(3):
            try:
                latest = await self.store.get(ChatSubagentMessage, message.id)
            except (
                NotFoundError
            ):  # diagnostic-expected: message deleted with its conversation
                return
            if not latest.awaiting_reply:
                return
            try:
                (
                    await self.store.update(
                        ChatSubagentMessage,
                        latest.id,
                        {
                            "awaiting_reply": False,
                            **({"note": _bounded(note, 1_000)} if note else {}),
                        },
                        expected_revision=latest.revision,
                    )
                )
                return
            except (
                ConflictError
            ):  # diagnostic-expected: a concurrent delivery won; reread and retry
                continue

    # -- start -------------------------------------------------------------

    async def _available_mcp_ids(self, parent_turn_id: str) -> list[str]:
        turn = await self.store.get(ChatTurn, parent_turn_id)
        session = await self.store.get(ChatSession, turn.session_id)
        engagement = await self.store.get(Engagement, session.engagement_id)
        scope = (
            (await self.store.get(ScopePolicy, engagement.scope_policy_id))
            if engagement.scope_policy_id
            else ScopePolicy(engagement_id=engagement.id)
        )
        return [
            item.id
            for item in (
                await catalog_mcp_profiles(
                    self.store,
                    bypass_permissions=scope.bypass_permissions,
                    engagement_id=session.engagement_id,
                )
            )
        ]

    async def start(
        self,
        invocation: ToolInvocation,
        *,
        task: str,
        name: str | None,
        context: str | None,
        reasoning_effort: str | None = None,
        capabilities: dict[str, Any] | None = None,
        tier: str | None = None,
        goal: Any = None,
    ) -> ChatSubagent:
        if not invocation.chat_turn_id:
            raise ToolNotPermitted(
                "subagents require a chat turn", rule="subagents.chat_turn"
            )
        # The catalog read can wait on a worker; it stays outside the lock so
        # one slow read does not hold up the parent's other starts.
        # Inherited and empty selections need no global catalog validation.
        available_mcp_ids = (
            await self._available_mcp_ids(invocation.chat_turn_id)
            if isinstance(capabilities, dict) and capabilities.get("mcp_server_ids")
            else []
        )
        parent_turn = await self.store.get(ChatTurn, invocation.chat_turn_id)
        key = parent_turn.session_id
        lock = self._start_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                return await self._start_unlocked(
                    invocation,
                    task=task,
                    name=name,
                    context=context,
                    reasoning_effort=reasoning_effort,
                    capabilities=capabilities,
                    available_mcp_ids=available_mcp_ids,
                    tier=tier,
                    goal=goal,
                )
        finally:
            if not lock.locked() and self._start_locks.get(key) is lock:
                del self._start_locks[key]

    async def _start_unlocked(
        self,
        invocation: ToolInvocation,
        *,
        task: str,
        name: str | None,
        context: str | None,
        reasoning_effort: str | None = None,
        capabilities: dict[str, Any] | None = None,
        available_mcp_ids: list[str],
        tier: str | None = None,
        goal: Any = None,
    ) -> ChatSubagent:
        from .chat import ChatCompletionRequest, ChatRequestMessage

        # Every refusal below comes before anything is stored, so each one
        # says it had no effect; the failure contract classifies it by type.
        if not invocation.chat_turn_id:
            raise ToolNotPermitted(
                "subagents require a chat turn", rule="subagents.chat_turn"
            )
        # start() holds the parent's start lock, so the sibling and idempotency
        # checks below stay valid until this start is stored.
        parent_turn = await self.store.get(ChatTurn, invocation.chat_turn_id)
        parent_session = await self.store.get(ChatSession, parent_turn.session_id)
        depth = await self.depth(parent_session)
        if depth >= SUBAGENT_DEPTH_CEILING:
            raise ToolNotPermitted(
                "subagent delegation depth is exhausted", rule="subagents.depth"
            )
        task = task.strip()
        if not task:
            raise refused_before_execution(
                InvalidToolArguments("task must describe the delegated work")
            )
        requested_effort = _known_effort(reasoning_effort)
        if reasoning_effort is not None and requested_effort is None:
            raise refused_before_execution(
                InvalidToolArguments(
                    "reasoning_effort must be one of " + ", ".join(REASONING_EFFORTS)
                )
            )
        tier = tier or "bulk"
        if tier not in SUBAGENT_TIERS:
            raise refused_before_execution(
                InvalidToolArguments("tier must be bulk or deep")
            )
        label = " ".join((name or task).split())[:80] or "Subagent"
        siblings = await self.for_session(parent_session.id)
        for existing in siblings:
            if (
                existing.parent_request.get("idempotency_key")
                == invocation.idempotency_key
            ):
                return existing
        snapshot = parent_turn.request_snapshot
        if depth and not snapshot.get("allow_subagents"):
            raise ToolNotPermitted(
                "this child was not assigned subagents", rule="subagents.turned_off"
            )
        _refuse_when_closed(parent_turn)
        child_goal = _goal_selection(
            goal,
            required=snapshot.get(SUBAGENT_GOALS_OFFERED_KEY) is True
            and await self._turn_goal_id(parent_turn) is not None,
        )
        limit = self._limit(parent_turn)
        mcp_server_ids = [
            item for item in snapshot.get("mcp_server_ids", []) if isinstance(item, str)
        ]
        selection = _capability_selection(capabilities, available_mcp_ids)
        if selection is not None and "mcp_server_ids" in selection:
            mcp_server_ids = selection["mcp_server_ids"]
        include_knowledge = bool((selection or {}).get("include_knowledge", False))
        allow_cloud_knowledge = bool(snapshot.get("cloud_knowledge_confirmed"))
        allow_subagents = bool((selection or {}).get("allow_subagents", False))
        child_limit = (selection or {}).get("max_active_subagents")
        if child_limit is not None and not allow_subagents:
            raise refused_before_execution(
                InvalidToolArguments(
                    "max_active_subagents requires allow_subagents for this child"
                )
            )
        if allow_subagents and depth + 1 >= SUBAGENT_DEPTH_CEILING:
            raise refused_before_execution(
                InvalidToolArguments(
                    "this child would reach the delegation depth ceiling"
                )
            )
        setting = snapshot.get("provider_subagent")
        if isinstance(setting, dict):
            provider_id = str(setting.get("provider_profile_id") or "")
            harness_id = str(setting.get("harness_profile_id") or "")
            model = str(setting.get("model") or "")
            forced_effort = _chosen_effort(setting.get("reasoning_effort"))
        elif parent_turn.backend == ChatBackend.PROVIDER:
            harness_id = ""
            provider_id = parent_turn.provider_profile_id or ""
            model = parent_turn.model
            forced_effort = _known_effort(snapshot.get("subagent_reasoning_effort"))
        else:
            raise ToolNotPermitted(
                "subagents are turned off for this conversation",
                rule="subagents.turned_off",
            )
        tier_note: str | None = None
        if tier == "deep":
            deep, source = await self._deep_tier(parent_session)
            if deep is None:
                tier_note = (
                    f"No deep tier applies ({source}), so this deep task runs "
                    "on the bulk tier. If it needs stronger reasoning, say so "
                    "in your answer so the operator can set a deep tier in "
                    "Goal models."
                )
            else:
                provider_id = str(deep.get("provider_profile_id") or "")
                harness_id = str(deep.get("harness_profile_id") or "")
                model = str(deep.get("model") or "")
                forced_effort = _chosen_effort(deep.get("reasoning_effort"))
        tools_enabled = bool(snapshot.get("include_oci_tools"))
        if parent_turn.backend == ChatBackend.HARNESS:
            tools_enabled = (
                bool(snapshot.get("command_runtime_snapshot"))
                and self.chat.automation_tool_platform is not None
            )
        if selection is not None and "command_runtime" in selection:
            tools_enabled = selection["command_runtime"]
        elif harness_id:
            # A harness can have vendor-native workspace and shell tools even
            # when its parent has no Nebula command-runtime snapshot.
            tools_enabled = True
        effort: SubagentEffort | None = forced_effort or requested_effort
        if not (provider_id or harness_id) or not model:
            raise ToolNotPermitted(
                "subagents need a selected runtime and model",
                rule="subagents.runtime_model",
            )
        # Butler delegates its own Core work, so its children run in Butler
        # mode with Butler's Core tools (#1140). A harness child is a Butler
        # control-assistant harness session: its Core tools come through the
        # gateway, it never has the vendor's native shell, and Butler's own
        # project gives it no workspace or command runtime.
        butler_child = parent_session.metadata.get("control_assistant") is True
        if butler_child and harness_id:
            tools_enabled = (
                tools_enabled and parent_session.engagement_id != BUTLER_HOME_PROJECT
            )
        if harness_id:
            (
                await self.validate_harness_setting(
                    parent_session.engagement_id, "", model, limit, effort, harness_id
                )
            )
        # Limits come after the rules: a call that is not permitted must not
        # be told to wait and retry.
        (await self._refuse_at_limits(parent_turn, siblings, limit))
        parent_request: dict[str, Any] = {
            "idempotency_key": invocation.idempotency_key,
            "tools_enabled": tools_enabled,
            "planning_enabled": bool(
                parent_turn.request_snapshot.get("planning_enabled", False)
            ),
            "include_knowledge": include_knowledge,
            "allow_cloud_knowledge": allow_cloud_knowledge,
            "allow_subagents": allow_subagents,
            "max_active_subagents": child_limit,
            "mcp_server_ids": mcp_server_ids,
            **({"capabilities": selection} if selection is not None else {}),
            "tier": tier,
            **({"tier_note": tier_note} if tier_note else {}),
        }
        parent_plan = await self.chat.plans.for_turn(parent_turn.id)
        plan_context = parent_session.metadata.get("delegated_plan_context")
        if parent_plan is not None and parent_plan.phase == "execution":
            plan_context = "Main agent's shared task plan:\n" + json.dumps(
                {
                    "plan_version": parent_plan.plan_version,
                    "steps": parent_plan.steps,
                    "tool_names": parent_plan.tool_names,
                    "native_categories": parent_plan.native_categories,
                    "files": parent_plan.files,
                    "no_file_work": parent_plan.no_file_work,
                    "unresolved_dependencies": parent_plan.unresolved_dependencies,
                },
                ensure_ascii=False,
            )
        elif (
            not plan_context
            and parent_session.harness_session_id
            and self.harness_runtime is not None
        ):
            try:
                native_plan = (
                    await self.harness_runtime.session_activity(
                        parent_session.harness_session_id
                    )
                ).plan
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.native_plan_unavailable",
                    "The parent harness plan could not be read for delegation.",
                    exc,
                    stage="subagent-plan",
                )
                native_plan = []
            if native_plan:
                plan_context = "Main agent's reported harness plan:\n" + json.dumps(
                    [item.model_dump(mode="json") for item in native_plan],
                    ensure_ascii=False,
                )
        if not plan_context and parent_turn.goal_id:
            main_goal = await self.store.get(ChatGoal, parent_turn.goal_id)
            if main_goal.plan:
                plan_context = "Main goal's plan:\n" + "\n".join(
                    f"{index}. {step}" for index, step in enumerate(main_goal.plan, 1)
                )
        if not isinstance(plan_context, str):
            plan_context = ""
        plan_context = _bounded(plan_context, 30_000)
        subagent_id = str(uuid4())
        cyber_access = (
            await self._inherited_cyber_access(parent_session, harness_id, model)
            if harness_id
            else None
        )
        harness_session = (
            (
                await self.harness_runtime.create_session(
                    engagement_id=parent_session.engagement_id,
                    profile_id=harness_id,
                    model=model,
                    mcp_server_ids=mcp_server_ids,
                    reasoning_effort=effort,
                    cyber_access_program=cyber_access,
                    tools_enabled=tools_enabled,
                    control_assistant=butler_child,
                )
            )
            if harness_id and self.harness_runtime is not None
            else None
        )
        child_session = ChatSession(
            id=str(uuid4()),
            engagement_id=parent_session.engagement_id,
            title=f"Subagent · {label}"[:300],
            backend=ChatBackend.HARNESS if harness_id else ChatBackend.PROVIDER,
            provider_profile_id=provider_id or None,
            harness_profile_id=harness_id or None,
            harness_session_id=harness_session.id if harness_session else None,
            model=model,
            parent_session_id=parent_session.id,
            metadata={
                "subagent_id": subagent_id,
                "subagent_parent_session_id": parent_session.id,
                "subagent_parent_turn_id": parent_turn.id,
                "planning_enabled": parent_request["planning_enabled"],
                **({SUBAGENT_GOAL_KEY: True} if child_goal is not None else {}),
                **({"control_assistant": True} if butler_child else {}),
                # A Butler child in Butler's own project works on its parent's
                # focus project; without it the child would act on Butler's.
                **(
                    {
                        "butler_focus_project": parent_session.metadata[
                            "butler_focus_project"
                        ]
                    }
                    if butler_child
                    and parent_session.metadata.get("butler_focus_project")
                    else {}
                ),
                **({"delegated_plan_context": plan_context} if plan_context else {}),
            },
        )
        record = ChatSubagent(
            id=subagent_id,
            engagement_id=parent_session.engagement_id,
            parent_session_id=parent_session.id,
            parent_turn_id=parent_turn.id,
            parent_backend=parent_turn.backend,
            child_session_id=child_session.id,
            provider_profile_id=provider_id,
            harness_profile_id=harness_id or None,
            model=model,
            reasoning_effort=effort,
            name=label,
            task=_bounded(task, 20_000),
            goal=child_goal,
            parent_request=parent_request,
        )
        async with self.store.transaction() as transaction:
            (await transaction.add(child_session))
            (await transaction.add(record))
        content = (
            task
            if not context or not context.strip()
            else (
                f"{task}\n\nContext from the delegating assistant:\n{context.strip()}"
            )
        )
        if plan_context:
            content += f"\n\n{plan_context}\nFollow the delegated task within this plan; report progress to the main agent."
        if child_goal is not None:
            # First, so a bounded prompt never loses it.
            content = f"{_goal_brief(child_goal)}\n\nTask:\n{content}"
        child_turn_id: str | None = None
        try:
            if harness_id:
                assert self.harness_runtime is not None and harness_session is not None
                _, child_turn, harness_turn = await self.harness_runtime.prepare_chat(
                    engagement_id=parent_session.engagement_id,
                    profile_id=harness_id,
                    model=model,
                    prompt=_bounded(content, 60_000),
                    chat_session_id=child_session.id,
                    harness_session_id=harness_session.id,
                    mcp_server_ids=None,
                    runtime_context=(
                        "\n\nYou are a subagent. Complete only the delegated task. "
                        "Your final answer is returned to the delegating assistant. "
                        "Lead with findings and state what you could not verify."
                    ),
                    include_knowledge=include_knowledge,
                    allow_cloud_knowledge=allow_cloud_knowledge,
                    allow_remote_mcp=True,
                    planning_enabled=parent_request["planning_enabled"],
                    hook_ids=(selection or {}).get("hook_ids", []),
                    skill_selections=(selection or {}).get("skills", []),
                    allowed_tool_names=(selection or {}).get("tool_names"),
                    allow_mcp_catalog=selection is None
                    or "mcp_server_ids" not in selection,
                    provider_subagent=(
                        {**(setting or {}), "max_active": child_limit}
                        if allow_subagents
                        else None
                    ),
                    ssh_environment_ids=(
                        await self._ssh_environment_ids(record, parent_turn)
                    ),
                    control_assistant=butler_child,
                )
                child_turn_id = child_turn.id
                record = await self.store.update(
                    ChatSubagent,
                    record.id,
                    {"child_turn_id": child_turn_id},
                    expected_revision=record.revision,
                )
                (await self.harness_runtime.start_chat_turn(harness_turn.id))
                return record
            prepared = await self.chat.prepare_owned(
                ChatCompletionRequest(
                    provider_id=provider_id,
                    engagement_id=parent_session.engagement_id,
                    session_id=child_session.id,
                    control_assistant=butler_child,
                    model=model,
                    messages=[
                        ChatRequestMessage(
                            role=ChatRole.USER, content=_bounded(content, 60_000)
                        )
                    ],
                    include_knowledge=include_knowledge,
                    allow_cloud_knowledge=allow_cloud_knowledge,
                    allow_subagents=allow_subagents,
                    subagent_provider_id=(setting or {}).get("provider_profile_id"),
                    subagent_harness_profile_id=(setting or {}).get(
                        "harness_profile_id"
                    ),
                    subagent_model=(setting or {}).get("model"),
                    max_active_subagents=child_limit,
                    tools_enabled=tools_enabled,
                    planning_enabled=parent_request["planning_enabled"],
                    mcp_server_ids=mcp_server_ids,
                    hook_ids=(selection or {}).get("hook_ids", []),
                    skill_selections=(selection or {}).get("skills", []),
                    allowed_tool_names=(selection or {}).get("tool_names"),
                    allow_mcp_catalog=(
                        selection is None or "mcp_server_ids" not in selection
                    ),
                    ssh_environment_ids=(
                        await self._ssh_environment_ids(record, parent_turn)
                    ),
                    # A provider parent only reached tool routing after its own
                    # cloud-transfer confirmation (or with a local provider). A
                    # harness chat's operator consented by turning on provider
                    # subagents for this model.
                    allow_cloud_tool_results=True,
                    reasoning_effort=_known_effort(effort),
                    stream=True,
                )
            )
            if prepared.turn is None:
                raise RuntimeError("subagent turn was not created")
            child_turn_id = prepared.turn.id
            async with self.store.transaction() as transaction:
                record = await transaction.update(
                    ChatSubagent,
                    record.id,
                    {"child_turn_id": child_turn_id},
                    expected_revision=record.revision,
                )
                await self.chat.provider_scheduler.enqueue(prepared.turn)
            (await self.chat.start_provider_turn(prepared))
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.subagent.start_failed",
                "A subagent could not be started.",
                exc,
                stage="subagent-start",
            )
            error = _bounded(
                f"Subagent could not start ({type(exc).__name__}): {exc}", 1_000
            )
            (await self._discard_unstarted(record, child_session, child_turn_id, error))
            raise SubagentNotStarted(error) from exc
        return record

    async def _refuse_at_limits(
        self,
        parent_turn: ChatTurn | None,
        siblings: Iterable[ChatSubagent],
        limit: int | None,
    ) -> None:
        """Refuse another running subagent at its goal's budget or the limit.

        The goal's token budget comes first: its subagents spend it (a child
        request that cannot fit fails), and waiting never refills it. The
        operator's running-at-once limit frees as soon as one finishes, so
        that refusal tells the model to wait and retry.
        """

        siblings = list(siblings)
        goal: ChatGoal | None = None
        goal_id = (
            await self._turn_goal_id(parent_turn) if parent_turn is not None else None
        )
        if goal_id is not None:
            try:
                goal = await self.store.get(ChatGoal, goal_id)
            except NotFoundError:  # diagnostic-expected: the goal was removed; its budget no longer bounds the parent
                goal = None
        if (
            goal is not None
            and goal.token_budget is not None
            and goal.usage.total_tokens >= goal.token_budget
        ):
            raise BudgetExhausted(
                "the goal's token budget is used up; raise it and resume the "
                "goal to delegate more",
                resource="goal_tokens",
                maximum=goal.token_budget,
                current=goal.usage.total_tokens,
            )
        running = len(self.active(siblings))
        if limit is not None and running >= limit:
            raise CapacityReached(
                f"the operator allows {limit} running at once and {running} "
                "already are; wait for one to finish",
                resource="running_subagents",
                maximum=limit,
                current=running,
            )
        parent_session_id = (
            parent_turn.session_id
            if parent_turn is not None
            else siblings[0].parent_session_id
            if siblings
            else None
        )
        if parent_session_id is None:
            return
        parent_session = await self.store.get(ChatSession, parent_session_id)
        depth = await self.depth(parent_session)
        root_session = parent_session
        while root_session.parent_session_id:
            root_session = await self.store.get(
                ChatSession, root_session.parent_session_id
            )
        mission_runs = await self.store.find_entities(
            AgentRun, {"metadata.supervisor_chat_session_id": root_session.id}
        )
        for mission in mission_runs:
            if mission.metadata.get(
                "supervisor_mode"
            ) != "conversation" or mission.status in {
                RunStatus.COMPLETE,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
                RunStatus.INTERRUPTED,
            }:
                continue
            if depth >= mission.budget.max_delegation_depth:
                raise ToolNotPermitted(
                    "Mission delegation depth is exhausted",
                    rule="subagents.mission_depth",
                )
            mission_running = len(
                self.active((await self.descendants_for_session(root_session.id)))
            )
            if mission_running >= mission.budget.max_concurrency:
                raise CapacityReached(
                    f"Mission allows {mission.budget.max_concurrency} running children and {mission_running} already are",
                    resource="mission_running_subagents",
                    maximum=mission.budget.max_concurrency,
                    current=mission_running,
                )

    async def _ssh_environment_ids(
        self, record: ChatSubagent, parent_turn: ChatTurn | None
    ) -> list[str]:
        """The SSH hosts a child may use: those its parent turn was given.

        Never None, which would mean every enabled host: a harness chat has no
        SSH selection and an unknown parent gives none, so a child can never
        reach a host the operator did not give the turn that delegated to it.
        """

        if parent_turn is None:
            return []
        # A provider turn stores its host snapshot beside the turn row.
        snapshot = await resolve_request_snapshot(
            self.store, parent_turn.request_snapshot, session_id=parent_turn.session_id
        )
        return await enabled_snapshot_ssh_ids(
            self.store, snapshot.get("ssh_environment_snapshot")
        )

    @staticmethod
    def _limit(parent_turn: ChatTurn) -> int | None:
        snapshot = parent_turn.request_snapshot
        harness_setting = snapshot.get("provider_subagent")
        return subagent_limit(
            harness_setting.get("max_active")
            if isinstance(harness_setting, dict)
            else snapshot.get("max_active_subagents")
        )

    async def _discard_unstarted(
        self,
        record: ChatSubagent,
        child_session: ChatSession,
        child_turn_id: str | None,
        error: str,
    ) -> None:
        """Remove what a subagent that never ran left behind.

        The failure goes back to the model as the tool result, so keeping the
        record would only leave an empty "Subagent · …" conversation in the
        list and post the same failure again once the parent replies. If the
        cleanup itself fails the record is kept terminal, so it neither blocks
        deleting the parent nor counts against the concurrency cap.
        """

        try:
            if child_turn_id is not None:
                child_turn = await self.store.get(ChatTurn, child_turn_id)
                if child_turn.backend == ChatBackend.PROVIDER:
                    (await self.chat.cancel_turn(child_turn_id))
            (await self.store.delete_chat_session(child_session.id))
            (await self.store.delete(ChatSubagent, record.id))
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.subagent.start_cleanup_failed",
                "A subagent that could not start left its records behind.",
                exc,
                stage="subagent-start",
            )
            try:
                latest = await self.get(record.id)
            except (
                NotFoundError
            ):  # diagnostic-expected: the record went with the child conversation
                return
            if latest.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
                return
            (
                await self.store.update(
                    ChatSubagent,
                    latest.id,
                    {
                        "status": ChatSubagentStatus.FAILED,
                        "finished_at": utc_now(),
                        "error": error,
                        # The parent already has this failure as its tool error.
                        "reported_at": utc_now(),
                        # A replay of the same start reports the same failure.
                        "parent_request": {
                            **latest.parent_request,
                            "not_started": True,
                        },
                    },
                    expected_revision=latest.revision,
                )
            )

    async def _deep_tier(
        self, parent_session: ChatSession
    ) -> tuple[dict[str, Any] | None, str]:
        """The usable deep tier for a delegation, or ``None`` and why not."""

        from .goal_runtime_routing import deep_subagent_runtime

        try:
            deep, source = await deep_subagent_runtime(self.store, parent_session)
        except Exception as exc:  # the bulk tier still runs the task
            record_caught_exception(
                "chat",
                "chat.subagent.deep_tier_unavailable",
                "The deep subagent tier could not be read; the bulk tier runs the task.",
                exc,
                stage="subagent-tier",
            )
            return None, "the deep tier could not be read"
        if deep is None or not deep.get("model"):
            return None, source
        try:
            if deep.get("provider_profile_id"):
                profile: Any = await self.store.get(
                    ProviderProfile, str(deep["provider_profile_id"])
                )
                allowed = (
                    not profile.model_allowlist
                    or deep["model"] in profile.model_allowlist
                )
            else:
                profile = await self.store.get(
                    HarnessProfile, str(deep.get("harness_profile_id") or "")
                )
                allowed = deep["model"] in profile.capabilities.models
        except (
            NotFoundError
        ):  # diagnostic-expected: the deep tier's profile was removed
            return None, "the deep tier's profile no longer exists"
        if not routable(profile) or not allowed:
            return (
                None,
                f"the deep tier's {profile.name} is disabled, held or no longer offers {deep['model']}",
            )
        return deep, source

    def start_output(self, record: ChatSubagent, *, harness: bool) -> dict[str, Any]:
        """The start result for ``record``, in the state it is actually in.

        ``start`` returns the child an earlier identical call started (a
        vendor retry, a replayed step), which may have finished since. Its
        real status goes back, so the model neither waits on a child that
        already reported nor takes a finished one for running. A start that
        never ran fails again the way it failed the first time.
        """

        wait_tool = "subagent.wait" if harness else "wait_subagents"
        message_tool = "subagent.message" if harness else "message_subagent"
        if record.status == ChatSubagentStatus.FAILED and (
            record.parent_request.get("not_started") is True
            # Rows kept by a failed cleanup before the marker existed.
            or (record.error or "").startswith("Subagent could not start")
        ):
            raise SubagentNotStarted(record.error or "subagent could not start")
        if record.status == ChatSubagentStatus.RUNNING:
            note = f"Running in parallel. Call {wait_tool} when you need its report."
        elif self._reported(record):
            note = (
                f"This call already started it, and it has {record.status.value}. "
                f"You received its report earlier; {message_tool} starts another "
                "round."
            )
        else:
            note = (
                f"This call already started it, and it has {record.status.value}. "
                + (
                    # A harness result carries unreceived reports as updates.
                    f"Its report comes in this result's updates or from {wait_tool}."
                    if harness
                    else f"Call {wait_tool} for its report."
                )
            )
        output: dict[str, Any] = {
            "subagent_id": record.id,
            "name": record.name,
            **({"model": record.model} if harness else {}),
            **(
                {"harness_profile_id": record.harness_profile_id}
                if record.harness_profile_id
                else {}
            ),
            "reasoning_effort": record.reasoning_effort or "model default",
            "tier": record.parent_request.get("tier") or "bulk",
            "status": record.status.value,
            "note": note,
        }
        if record.goal is not None:
            output["goal_status"] = subagent_goal_state(record)
        if record.parent_request.get("tier_note"):
            output["tier_note"] = record.parent_request["tier_note"]
        if record.parent_request.get("tier") == "deep" and not harness:
            output["model"] = record.model
        return output

    # -- rounds ------------------------------------------------------------

    async def _start_round(
        self,
        record: ChatSubagent,
        *,
        parent_turn_id: str | None,
        usage: ChatTokenUsage | None = None,
        report: str | None = None,
        continue_goal: bool = False,
    ) -> ChatSubagent:
        """Run the child again, in its own conversation, on the parent's
        unread messages. The record is running again when this returns.

        ``continue_goal`` starts the round without a message: the child's
        last one ended before it declared its goal's outcome. A round started
        by a message reopens a goal the child had declared.

        The new round clears the record's report. ``report``, or a finished
        round's report the parent has not received, becomes a message to the
        parent in the same write, so it arrives once whatever happens next.

        Preparing the round awaits, so the record is compared with the one
        the round was started from before the new turn runs: a stop, or a
        settle or round that got there first, cancels the prepared turn
        instead of leaving it running under a record that no longer owns it.
        """

        from .chat import ChatCompletionRequest, ChatRequestMessage

        if record.id in self._stopping:
            raise SubagentRoundSuperseded(f"{record.name} is being stopped")
        started_from = (record.status, record.child_turn_id)
        if record.pending_goal_charge_turn_id is not None:
            # An earlier debit failed. Settle it while the record still names
            # its turn; the next settle writes its own.
            uncharged = await self._child_turn(record)
            if (
                uncharged is not None
                and uncharged.id == record.pending_goal_charge_turn_id
            ):
                await self._charge_parent_goal(record, uncharged)
        pending = await self.messages_for(
            record.id,
            ChatSubagentMessageDirection.TO_CHILD,
            ChatSubagentMessageStatus.PENDING,
        )
        if not pending and not (continue_goal and record.goal is not None):
            raise RuntimeError("there is no unread message to start a round with")
        body = (
            pending[0].content
            if len(pending) == 1
            else "\n\n".join(
                f"{index}. {item.content}" for index, item in enumerate(pending, 1)
            )
        )
        if pending:
            prompt = (
                "The delegating assistant sent you "
                + ("a message" if len(pending) == 1 else "messages")
                + f" after your last report:\n\n{body}"
            )
            if record.goal is not None:
                prompt = (
                    "Your goal is open again, with the message below. The message "
                    "takes precedence where they differ.\n\n"
                    f"{_goal_brief(record.goal)}\n\n{prompt}"
                )
        else:
            assert record.goal is not None
            prompt = _goal_continue_prompt(record.goal)
        model = record.model
        provider_id = record.provider_profile_id
        if not model or not provider_id:
            child = await self.store.get(ChatSession, record.child_session_id)
            model = model or child.model
            provider_id = provider_id or child.provider_profile_id
        flags = record.parent_request
        selection = flags.get("capabilities") or {}
        # The round runs for the parent turn that sent the message, or, when
        # Core starts it after a report, for the turn the child already has.
        driving_turn = await self._parent_turn(record, parent_turn_id)
        if record.harness_profile_id:
            if self.harness_runtime is None:
                raise RuntimeError("harness subagent runtime is unavailable")
            child = await self.store.get(ChatSession, record.child_session_id)
            _, next_turn, harness_turn = await self.harness_runtime.prepare_chat(
                engagement_id=record.engagement_id,
                profile_id=record.harness_profile_id,
                model=model,
                prompt=_bounded(prompt, 60_000),
                chat_session_id=child.id,
                harness_session_id=child.harness_session_id,
                control_assistant=child.metadata.get("control_assistant") is True,
                mcp_server_ids=None,
                include_knowledge=bool(flags.get("include_knowledge")),
                allow_cloud_knowledge=bool(flags.get("allow_cloud_knowledge")),
                planning_enabled=False,
                allow_remote_mcp=True,
                hook_ids=selection.get("hook_ids", []),
                skill_selections=selection.get("skills", []),
                allowed_tool_names=selection.get("tool_names"),
                allow_mcp_catalog="mcp_server_ids" not in selection,
                ssh_environment_ids=(
                    await self._ssh_environment_ids(record, driving_turn)
                ),
            )
            prepared = None
        else:
            child = await self.store.get(ChatSession, record.child_session_id)
            prepared = await self.chat.prepare_owned(
                ChatCompletionRequest(
                    provider_id=provider_id or "",
                    engagement_id=record.engagement_id,
                    session_id=record.child_session_id,
                    control_assistant=child.metadata.get("control_assistant") is True,
                    model=model,
                    messages=[
                        ChatRequestMessage(
                            role=ChatRole.USER,
                            content=_bounded(prompt, 60_000),
                        )
                    ],
                    include_knowledge=bool(flags.get("include_knowledge")),
                    allow_cloud_knowledge=bool(flags.get("allow_cloud_knowledge")),
                    allow_subagents=bool(flags.get("allow_subagents")),
                    max_active_subagents=flags.get("max_active_subagents"),
                    tools_enabled=bool(flags.get("tools_enabled")),
                    planning_enabled=False,
                    mcp_server_ids=list(flags.get("mcp_server_ids") or []),
                    hook_ids=selection.get("hook_ids", []),
                    skill_selections=selection.get("skills", []),
                    allowed_tool_names=selection.get("tool_names"),
                    allow_mcp_catalog="mcp_server_ids" not in selection,
                    ssh_environment_ids=(
                        await self._ssh_environment_ids(record, driving_turn)
                    ),
                    allow_cloud_tool_results=True,
                    reasoning_effort=_known_effort(record.reasoning_effort),
                    stream=True,
                )
            )
            if prepared.turn is None:
                raise RuntimeError("subagent turn was not created")
            next_turn = prepared.turn
        try:
            for attempt in range(1, REVISE_ATTEMPTS + 1):
                latest = await self.get(record.id)
                unread = [
                    item
                    for item in (
                        await self.messages_for(
                            record.id,
                            ChatSubagentMessageDirection.TO_CHILD,
                            ChatSubagentMessageStatus.PENDING,
                        )
                    )
                    if item.id in {message.id for message in pending}
                ]
                if (
                    record.id in self._stopping
                    or (latest.status, latest.child_turn_id) != started_from
                    or len(unread) != len(pending)
                ):
                    raise SubagentRoundSuperseded(
                        f"{record.name} changed while its next round was prepared"
                    )
                carried = await self._carried_report(latest, report)
                changes: dict[str, Any] = {
                    "status": ChatSubagentStatus.RUNNING,
                    "finished_at": None,
                    "result": "",
                    "error": None,
                    "result_message_id": None,
                    "reported_at": None,
                    "child_turn_id": next_turn.id,
                    "rounds": latest.rounds + 1,
                    **(
                        {
                            "goal": latest.goal.model_copy(
                                update={
                                    "status": "active",
                                    "summary": "",
                                    "evidence": [],
                                    "continuations": 0
                                    if pending
                                    else latest.goal.continuations + 1,
                                }
                            )
                        }
                        if latest.goal is not None
                        else {}
                    ),
                    **({"usage": usage} if usage is not None else {}),
                    **(
                        {"parent_turn_id": parent_turn_id}
                        if parent_turn_id is not None
                        else {}
                    ),
                    # A reply that messages a retracted subagent adopts it again.
                    **(
                        {
                            "parent_request": {
                                key: value
                                for key, value in latest.parent_request.items()
                                if key != "_retracted"
                            }
                        }
                        if parent_turn_id is not None and _retracted(latest)
                        else {}
                    ),
                }
                try:
                    async with self.store.transaction() as transaction:
                        record = await transaction.update(
                            ChatSubagent,
                            latest.id,
                            changes,
                            expected_revision=latest.revision,
                        )
                        if carried is not None:
                            await transaction.add(carried)
                        if prepared is not None:
                            await self.chat.provider_scheduler.enqueue(next_turn)
                    break
                except RevisionConflict:  # diagnostic-expected: the round's charge or its report's delivery saved first; decide again on that
                    if attempt == REVISE_ATTEMPTS:
                        raise
            await self._mark_messages(pending, ChatSubagentMessageStatus.DELIVERED)
        except Exception:
            if prepared is not None:
                (await self.chat.cancel_turn(next_turn.id))
            elif self.harness_runtime is not None:
                await self.harness_runtime.cancel_turn(
                    harness_turn.id,
                    reason="The subagent changed before this round started.",
                )
            raise
        if prepared is not None:
            (await self.chat.start_provider_turn(prepared))
        else:
            assert self.harness_runtime is not None
            (await self.harness_runtime.start_chat_turn(harness_turn.id))
        self._notify()
        return record

    async def _carried_report(
        self, record: ChatSubagent, report: str | None
    ) -> ChatSubagentMessage | None:
        """The message that keeps a finished round's report for the parent."""

        if report is None:
            if (
                record.status not in CHAT_SUBAGENT_TERMINAL_STATUSES
                or self._reported(record)
                or _retracted(record)
            ):
                return None
            report = await self._report_text(record)
        return ChatSubagentMessage(
            engagement_id=record.engagement_id,
            subagent_id=record.id,
            parent_session_id=record.parent_session_id,
            direction=ChatSubagentMessageDirection.TO_PARENT,
            content=_bounded(
                f"Report for round {record.rounds} (it is now working on your "
                f"newer message in round {record.rounds + 1}):\n\n"
                + (
                    _report_excerpt(report, MESSAGE_CHARACTERS - 200)
                    or "No report was produced."
                ),
                MESSAGE_CHARACTERS,
            ),
            # Already shown in the transcript, though a harness has not read it.
            posted_message_id=record.result_message_id,
        )

    # -- messages ----------------------------------------------------------

    async def send_to_child(
        self,
        parent_session_id: str,
        subagent_id: str,
        content: str,
        *,
        parent_turn_id: str | None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Deliver a parent's message to one of its subagents."""

        record = await self._owned(parent_session_id, subagent_id)
        content = content.strip()
        if not content:
            raise refused_before_execution(
                InvalidToolArguments("message must say something")
            )
        existing = await self._existing_message(record, idempotency_key)
        if existing is not None:
            return {
                "subagent_id": record.id,
                "message_id": existing.id,
                "status": record.status.value,
                "delivery": "already_sent",
            }
        if record.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
            # Another round is another running subagent: the same limits
            # apply, before the message is stored.
            driving_turn = (
                (await self.store.get(ChatTurn, parent_turn_id))
                if parent_turn_id
                else None
            )
            if driving_turn is not None:
                _refuse_when_closed(driving_turn)
            (
                await self._refuse_at_limits(
                    driving_turn,
                    (await self.for_session(parent_session_id)),
                    self._limit(driving_turn) if driving_turn is not None else None,
                )
            )
            message = await self._add_message(
                record,
                ChatSubagentMessageDirection.TO_CHILD,
                content,
                idempotency_key=idempotency_key,
            )
            previous = record.status.value
            try:
                record = await self._start_round(record, parent_turn_id=parent_turn_id)
            except SubagentRoundSuperseded as exc:  # diagnostic-expected: it was stopped or started another round first; the model is told
                reason = f"Another round did not start: {exc}."
                (
                    await self._mark_messages(
                        [message], ChatSubagentMessageStatus.UNDELIVERED, reason
                    )
                )
                raise SubagentNotStarted(
                    f"{reason} The message was not delivered."
                ) from exc
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.round_start_failed",
                    "A message could not start another subagent round.",
                    exc,
                    stage="subagent-message",
                )
                reason = _bounded(
                    f"Another round could not start ({type(exc).__name__}): {exc}",
                    1_000,
                )
                (
                    await self._mark_messages(
                        [message], ChatSubagentMessageStatus.UNDELIVERED, reason
                    )
                )
                raise SubagentNotStarted(
                    f"{reason} The message was not delivered."
                ) from exc
            return {
                "subagent_id": record.id,
                "message_id": message.id,
                "status": record.status.value,
                "round": record.rounds,
                "delivery": "new_round",
                "note": (
                    f"It had {previous}. Your message started round "
                    f"{record.rounds} in the same conversation, which keeps its "
                    "earlier work; its report arrives like the first."
                ),
            }
        message = await self._add_message(
            record,
            ChatSubagentMessageDirection.TO_CHILD,
            content,
            idempotency_key=idempotency_key,
        )
        question = await self.open_question(record.id)
        if question is not None:
            (await self._close_question(question, None))
        if record.harness_profile_id and question is None:
            turn = await self._child_turn(record)
            if turn is not None and turn.harness_turn_id and self.harness_runtime:
                try:
                    await self.harness_runtime.steer_turn(
                        turn.harness_turn_id,
                        content,
                        actor_id="subagent-parent",
                        title="Delegating assistant",
                        summary="The delegating assistant sent new instructions.",
                    )
                except Exception:  # diagnostic-expected: a finishing harness cannot accept a steer; the report names the unread message
                    pass
                else:
                    (
                        await self._mark_messages(
                            [message], ChatSubagentMessageStatus.DELIVERED
                        )
                    )
                    return {
                        "subagent_id": record.id,
                        "message_id": message.id,
                        "status": record.status.value,
                        "delivery": "steered",
                    }
        turn = await self._child_turn(record)
        output: dict[str, Any] = {
            "subagent_id": record.id,
            "message_id": message.id,
            "status": record.status.value,
        }
        if question is not None:
            output["delivery"] = "answered"
            output["note"] = (
                "It was paused on its question; your message is the answer and "
                "it has resumed."
            )
            if turn is not None:
                await self._resume_waiting_turn(turn)
        elif turn is not None and turn.status == ChatTurnStatus.WAITING_APPROVAL:
            pending_step = (
                (await self.chat._turn_history(turn))[-1]
                if (await self.chat._turn_history(turn))
                else {}
            )
            output["delivery"] = "queued"
            output["note"] = (
                "It is waiting for the operator to approve "
                f"{pending_step.get('name') or 'a tool call'}; it reads your "
                "message when it continues."
            )
        elif turn is not None and turn.status == ChatTurnStatus.FINALIZING:
            output["delivery"] = "queued"
            output["note"] = (
                "It is writing its report; your message starts another round "
                "right after it."
            )
        else:
            output["delivery"] = "queued"
            output["note"] = "It reads your message before its next step."
        return output

    async def send_to_parent(
        self,
        invocation: ToolInvocation,
        content: str,
        *,
        wait_for_reply: bool,
    ) -> ChatSubagentMessage:
        """Deliver a subagent's message, or question, to its parent."""

        record = await self._invoking_child(invocation)
        content = content.strip()
        if not content:
            raise refused_before_execution(
                InvalidToolArguments("message must say something")
            )
        existing = await self._existing_message(record, invocation.idempotency_key)
        if existing is not None:
            return existing
        message = await self._add_message(
            record,
            ChatSubagentMessageDirection.TO_PARENT,
            content,
            expects_reply=wait_for_reply,
            idempotency_key=invocation.idempotency_key,
        )
        if not wait_for_reply:
            # A question is delivered once the child has paused for it, so a
            # reply always finds a turn to resume.
            await self._deliver(record)
        return message

    async def read_parent_messages(self, invocation: ToolInvocation) -> dict[str, Any]:
        record = await self._invoking_child(invocation)
        return (await self._child_inbox(record)) or {
            "messages": [],
            "note": "No new messages from the delegating assistant.",
        }

    async def _invoking_child(self, invocation: ToolInvocation) -> ChatSubagent:
        if not invocation.chat_session_id:
            raise ToolNotPermitted(
                "only a subagent can message its parent", rule="subagents.parent"
            )
        session = await self.store.get(ChatSession, invocation.chat_session_id)
        record = await self._for_child_session(session)
        if record is None:
            raise ToolNotPermitted(
                "only a subagent can message its parent", rule="subagents.parent"
            )
        if (
            record.status in CHAT_SUBAGENT_TERMINAL_STATUSES
            or record.child_turn_id != invocation.chat_turn_id
        ):
            raise ToolNotPermitted(
                "this subagent round has already ended", rule="subagents.round_ended"
            )
        return record

    _CHILD_INBOX_NOTE = (
        "From the assistant that delegated your task. Act on them; they "
        "take precedence over the original task where they differ."
    )

    async def _child_inbox_items(self, record: ChatSubagent) -> list[DeliveryItem]:
        items: list[DeliveryItem] = []
        for message in await self.messages_for(
            record.id,
            ChatSubagentMessageDirection.TO_CHILD,
            ChatSubagentMessageStatus.PENDING,
        ):

            def make(
                text: str,
                part: str | None,
                last: bool,
                message_id: str = message.id,
            ) -> dict[str, Any]:
                del last
                return {
                    "message_id": message_id,
                    "content": text,
                    **({"part": part} if part else {}),
                }

            # One key: the parent's messages keep their order.
            items.append(
                DeliveryItem(
                    key="parent", text=message.content, make=make, source=message
                )
            )
        return items

    def _child_render(self, views: list[dict[str, Any]], more: bool) -> dict[str, Any]:
        output: dict[str, Any] = {"messages": views, "note": self._CHILD_INBOX_NOTE}
        if more:
            output["more_messages"] = (
                "More messages did not fit in this result; Core delivers them "
                "before your next step."
            )
        return output

    async def _child_inbox(self, record: ChatSubagent) -> dict[str, Any] | None:
        """Unread parent messages for a working subagent, as one result that
        fits; only the messages it carries are marked read."""

        items = await self._child_inbox_items(record)
        if not items:
            return None
        results, left = pack_delivery(items, self._child_render, provider_result_fits)
        delivered = results[0].delivered if results else []
        (
            await self._mark_messages(
                [item.source for item in delivered], ChatSubagentMessageStatus.DELIVERED
            )
        )
        return self._child_render(results[0].views if results else [], bool(left))

    def _core_results(
        self,
        items: list[DeliveryItem],
        render: Render,
        summary: Callable[[PackedResult], str],
    ) -> tuple[list[tuple[dict[str, Any], str]], list[DeliveryItem]]:
        """``items`` as results Core adds before a routing step, in parts
        where one is too long, and the items they carry in full."""

        results, left = pack_delivery(
            items,
            render,
            provider_result_fits,
            parts=True,
            max_results=CORE_DELIVERY_RESULTS,
        )
        return [
            (
                render(result.views, bool(left) and index == len(results)),
                summary(result),
            )
            for index, result in enumerate(results, 1)
        ], [item for result in results for item in result.delivered]

    async def routing_delivery(
        self, turn: ChatTurn, tool_names: Collection[str]
    ) -> CoreDelivery | None:
        """What a working provider turn must receive before its next step.

        Returns the results of the steps Core adds for it:
        ``read_parent_messages`` for a subagent with unread parent messages,
        ``list_subagents`` for a parent with unread subagent messages or
        reports. Each result fits the model-delivery bound, and one message
        or report too long for a result arrives in numbered parts.
        """

        try:
            session = await self.store.get(ChatSession, turn.session_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: conversation deleted mid-turn; nothing to deliver
            return None
        if is_subagent_session(session):
            record = await self._for_child_session(session)
            if (
                "read_parent_messages" in tool_names
                and record is not None
                and record.child_turn_id == turn.id
            ):
                items = await self._child_inbox_items(record)
                if items:
                    child_results, delivered = self._core_results(
                        items,
                        self._child_render,
                        lambda result: (
                            _parts_summary(result)
                            or _count(len(result.delivered), "message")
                            + " from the delegating assistant"
                        ),
                    )
                    return CoreDelivery(
                        "read_parent_messages",
                        child_results,
                        lambda: self._mark_messages(
                            [item.source for item in delivered],
                            ChatSubagentMessageStatus.DELIVERED,
                        ),
                    )
        if "list_subagents" not in tool_names or not (await self._has_news(session.id)):
            return None
        entries = await self._news((await self.for_session(session.id)), everyone=False)

        def render(views: list[dict[str, Any]], more: bool) -> dict[str, Any]:
            note = (
                "Core delivered this update because your subagents sent messages "
                "or finished since your last step."
            )
            if any("report_part" in view or _has_message_part(view) for view in views):
                note += (
                    " A report or message too long for one result arrives in "
                    "numbered parts (report_part, part) over consecutive results."
                )
            output: dict[str, Any] = {
                "delivered_by": "nebula",
                "note": note,
                "subagents": views,
            }
            waiting = [
                view["subagent_id"]
                for view in views
                if view.get("waiting_for") == "your_reply"
            ]
            if waiting:
                output["awaiting_your_reply"] = waiting
            if more:
                output["more_updates"] = (
                    "More updates are ready; Core delivers them before your next step."
                )
            return output

        parent_results, delivered = self._core_results(
            [item for _, _, items in entries for item in items],
            render,
            lambda result: (
                _parts_summary(result)
                or self._update_summary(_update_of(result.delivered))
            ),
        )
        if not parent_results:
            return None
        return CoreDelivery(
            "list_subagents",
            parent_results,
            lambda: self.mark_delivered(_update_of(delivered)),
        )

    async def _has_news(self, parent_session_id: str) -> bool:
        """Cheaply: does the parent have an unread subagent message or report?"""

        if any(
            item.status in CHAT_SUBAGENT_TERMINAL_STATUSES and not self._reported(item)
            for item in (await self.for_session(parent_session_id))
        ):
            return True
        return bool(
            (
                await self.store.find_entities(
                    ChatSubagentMessage,
                    {
                        "parent_session_id": parent_session_id,
                        "direction": ChatSubagentMessageDirection.TO_PARENT.value,
                        "status": ChatSubagentMessageStatus.PENDING.value,
                    },
                    limit=1,
                )
            )
        )

    @staticmethod
    def _update_summary(update: ParentUpdate) -> str:
        parts: list[str] = []
        if update.messages:
            count = len(update.messages)
            parts.append(f"{count} subagent message{'' if count == 1 else 's'}")
        if update.records:
            count = len(update.records)
            parts.append(f"{count} subagent report{'' if count == 1 else 's'}")
        return " and ".join(parts) + " received" if parts else "Subagent status"

    # -- stop --------------------------------------------------------------

    async def stop(
        self, subagent_id: str, *, reason: str | None = None
    ) -> ChatSubagent:
        """Stop a running subagent; ``reason`` is the error its report gives.

        Nothing it has not read may start another round while it stops, and
        a round that started anyway, in the window before this call, is
        stopped too: when this returns no turn of the subagent is running.
        """

        record = await self.get(subagent_id)
        failures = await self.stop_many(
            self.active((await self.for_session(record.child_session_id))),
            reason=reason or "Its supervising subagent was stopped.",
        )
        if failures:
            raise failures[0]
        if record.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
            return record
        # Two stops of one subagent can overlap: the first keeps its reason and
        # the guard against another round until it is done.
        owned = record.id not in self._stopping
        if owned:
            self._stopping[record.id] = _bounded(reason, 1_000) if reason else None
        try:
            (
                await self._mark_messages(
                    (
                        await self.messages_for(
                            record.id,
                            ChatSubagentMessageDirection.TO_CHILD,
                            ChatSubagentMessageStatus.PENDING,
                        )
                    ),
                    ChatSubagentMessageStatus.UNDELIVERED,
                    "The subagent stopped before reading it.",
                )
            )
            stopped_turns: set[str] = set()
            while True:
                record = await self.get(subagent_id)
                turn_id = record.child_turn_id
                if (
                    record.status in CHAT_SUBAGENT_TERMINAL_STATUSES
                    or not turn_id
                    or turn_id in stopped_turns
                ):
                    break
                stopped_turns.add(turn_id)
                child_turn = await self.store.get(ChatTurn, turn_id)
                if child_turn.backend == ChatBackend.HARNESS:
                    if self.harness_runtime is None or not child_turn.harness_turn_id:
                        raise RuntimeError("harness subagent runtime is unavailable")
                    await self.harness_runtime.cancel_turn(
                        child_turn.harness_turn_id,
                        reason=reason
                        or "The delegating assistant stopped this subagent.",
                    )
                else:
                    await self.chat.stop_provider_turn(turn_id)
                latest = await self.get(record.id)
                if latest.child_turn_id == turn_id:
                    await self._child_settled(
                        latest, (await self.store.get(ChatTurn, turn_id))
                    )
            record = await self.get(record.id)
            if record.status not in CHAT_SUBAGENT_TERMINAL_STATUSES:
                record = await self.store.update(
                    ChatSubagent,
                    record.id,
                    {
                        "status": ChatSubagentStatus.STOPPED,
                        "finished_at": utc_now(),
                        "error": self._stopping.get(record.id)
                        or "Stopped before it started.",
                    },
                    expected_revision=record.revision,
                )
                self._notify()
                await self._deliver(record)
        finally:
            if owned:
                self._stopping.pop(subagent_id, None)
        return record

    async def stop_many(
        self, records: Iterable[ChatSubagent], *, reason: str | None = None
    ) -> list[Exception]:
        """Stop subagents together; returns the failures, each one recorded.

        One failure never leaves the others running. Delivering to a parent
        rereads its conversation, so each parent receives every report in one
        delivery after its subagents stopped, not one delivery per subagent.
        """

        records = list(records)
        if not records:
            return []
        parents = {record.parent_session_id: record.id for record in records}
        for parent_session_id in parents:
            self._held_deliveries[parent_session_id] = (
                self._held_deliveries.get(parent_session_id, 0) + 1
            )
        try:
            outcomes = await asyncio.gather(
                *(self.stop(record.id, reason=reason) for record in records),
                return_exceptions=True,
            )
        finally:
            for parent_session_id in parents:
                self._held_deliveries[parent_session_id] -= 1
                if not self._held_deliveries[parent_session_id]:
                    del self._held_deliveries[parent_session_id]
        failures: list[Exception] = []
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                failures.append(outcome)
                record_caught_exception(
                    "chat",
                    "chat.subagent.stop_failed",
                    "A subagent could not be stopped with the others.",
                    outcome,
                    stage="subagent-stop",
                )
            elif isinstance(outcome, BaseException):
                raise outcome
        for subagent_id in parents.values():
            try:
                await self._deliver((await self.get(subagent_id)))
            except Exception as exc:
                failures.append(exc)
                record_caught_exception(
                    "chat",
                    "chat.subagent.stop_delivery_failed",
                    "Stopped subagents could not report to their conversation.",
                    exc,
                    stage="subagent-deliver",
                )
        return failures

    async def retract(
        self, transaction: StoreTransaction, record: ChatSubagent, *, retraction_id: str
    ) -> None:
        """Detach a subagent whose delegating reply the operator edited away.

        Its reports and messages are never posted or delivered to the edited
        conversation: it counts as received, and the mark tells delivery to
        pass it by.
        """

        if _retracted(record):
            return
        (
            await transaction.update(
                ChatSubagent,
                record.id,
                {
                    "parent_request": {
                        **record.parent_request,
                        "_retracted": {
                            "retraction_id": retraction_id,
                            "at": utc_now().isoformat(),
                        },
                    },
                    **(
                        {"reported_at": utc_now()} if record.reported_at is None else {}
                    ),
                },
                expected_revision=record.revision,
            )
        )

    async def close_retracted_messages(self, record: ChatSubagent) -> None:
        (
            await self._mark_messages(
                (
                    await self.messages_for(
                        record.id,
                        ChatSubagentMessageDirection.TO_PARENT,
                        ChatSubagentMessageStatus.PENDING,
                    )
                ),
                ChatSubagentMessageStatus.UNDELIVERED,
                RETRACTED_NOTE,
            )
        )

    async def stop_retracted(self, parent_session_id: str) -> None:
        """Stop the running subagents of an exchange the operator edited away."""

        await self.stop_many(
            [
                record
                for record in self.active((await self.for_session(parent_session_id)))
                if _retracted(record)
            ],
            reason=(
                "The operator edited the message this subagent was "
                "working for, so it was stopped."
            ),
        )

    async def stop_for_parent_turn(
        self, parent_turn_id: str, *, reason: str | None = None
    ) -> None:
        await self.stop_many(
            await self.store.find_entities(
                ChatSubagent,
                {
                    "parent_turn_id": parent_turn_id,
                    "status": ChatSubagentStatus.RUNNING.value,
                },
            ),
            reason=reason,
        )

    # -- waiting -----------------------------------------------------------

    async def resolve_wait(
        self, parent_session_id: str, ids: list[str] | None
    ) -> list[ChatSubagent]:
        records = await self.for_session(parent_session_id)
        if ids:
            by_id = {item.id: item for item in records}
            missing = [item for item in ids if item not in by_id]
            if missing:
                raise refused_before_execution(
                    InvalidToolArguments(f"unknown subagent ids: {', '.join(missing)}")
                )
            return [by_id[item] for item in dict.fromkeys(ids)]
        # With none running, the finished ones whose reports the parent has
        # not received; a goal parent that never goes idle would otherwise
        # wait on every child it ever had.
        return self.active(records) or [
            item
            for item in records
            if item.status in CHAT_SUBAGENT_TERMINAL_STATUSES
            and not self._reported(item)
            and not _retracted(item)
        ]

    async def wait_satisfied(self, ids: list[str], mode: str) -> bool:
        """A parent wait ends when its subagents finish (all or any), or as
        soon as one of them sends a message or waits on a question."""

        with self.store.database.read_only():
            records = [(await self.get(item)) for item in ids]
        if await self.messages_for(
            ids, ChatSubagentMessageDirection.TO_PARENT, awaiting_or_pending=True
        ):
            return True
        finished = [
            item for item in records if item.status in CHAT_SUBAGENT_TERMINAL_STATUSES
        ]
        return bool(finished) if mode == "any" else len(finished) == len(records)

    async def wait_ready(self, wait: dict[str, Any]) -> bool:
        reply_to = wait.get("reply_to")
        if isinstance(reply_to, str):
            try:
                question = await self.store.get(ChatSubagentMessage, reply_to)
            except NotFoundError:  # diagnostic-expected: question deleted with its conversation; stop waiting
                return True
            return not question.awaiting_reply
        ids = [str(item) for item in wait.get("ids") or []]
        return await self.wait_satisfied(
            ids, "any" if wait.get("mode") == "any" else "all"
        )

    async def wait_result(self, wait: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """The tool result that ends a satisfied wait, and its summary."""

        reply_to = wait.get("reply_to")
        if isinstance(reply_to, str):
            try:
                question = await self.store.get(ChatSubagentMessage, reply_to)
                record = await self.get(question.subagent_id)
            except (
                NotFoundError
            ):  # diagnostic-expected: the conversation went away while it waited
                return {
                    "reply": None,
                    "note": "The delegating conversation no longer exists.",
                }, "No reply"
            inbox = await self._child_inbox(record)
            if inbox is not None:
                count = len(inbox["messages"])
                if not count:
                    return inbox, "The reply arrives before the next step"
                return inbox, f"{count} repl{'y' if count == 1 else 'ies'} received"
            return {
                "reply": None,
                "note": question.note or "No reply arrived.",
            }, "No reply"
        ids = [str(item) for item in wait.get("ids") or []]
        output = await self.wait_output(ids)
        received = sum(
            1
            for view in output["subagents"]
            if "report" in view and "report_part" not in view
        )
        summary = f"{received} subagent report{'' if received == 1 else 's'} received"
        if output.get("awaiting_your_reply"):
            summary += "; a subagent is waiting for your reply"
        elif any(view.get("messages") for view in output["subagents"]):
            summary += "; subagent messages received"
        if output.get("more_updates"):
            summary += "; more follow"
        return output, summary

    async def wait_output(
        self, ids: list[str], *, harness: bool = False, mark: bool = True
    ) -> dict[str, Any]:
        """The result of a satisfied or timed-out wait on ``ids``.

        It carries each report and message the parent has not received as far
        as the result has room; a report received earlier is not sent again.
        ``mark`` is off when nobody is left to read the result.
        """

        records = [(await self.get(item)) for item in ids]
        still_running = [
            item.id
            for item in records
            if item.status not in CHAT_SUBAGENT_TERMINAL_STATUSES
        ]

        def render(views: list[dict[str, Any]], more: bool) -> dict[str, Any]:
            output: dict[str, Any] = {
                "subagents": views,
                "still_running": still_running,
            }
            waiting = [
                view["subagent_id"]
                for view in views
                if view.get("waiting_for") == "your_reply"
            ]
            if waiting:
                output["awaiting_your_reply"] = waiting
                output["note"] = (
                    "These subagents are paused until you answer their question "
                    "with a message; waiting again returns at once while they are."
                )
            if more:
                output["more_updates"] = self._more_note(harness)
            return output

        update = await self._parent_update(
            records,
            everyone=True,
            render=render,
            fits=harness_result_fits if harness else provider_result_fits,
            force_first=harness,
        )
        if mark:
            (await self.mark_delivered(update))
        return update.output

    async def list_output(
        self, parent_session_id: str, *, harness: bool = False
    ) -> dict[str, Any]:
        def render(views: list[dict[str, Any]], more: bool) -> dict[str, Any]:
            return {
                "subagents": views,
                **({"more_updates": self._more_note(harness)} if more else {}),
            }

        update = await self._parent_update(
            (await self.for_session(parent_session_id)),
            everyone=True,
            render=render,
            fits=harness_result_fits if harness else provider_result_fits,
            force_first=harness,
        )
        (await self.mark_delivered(update))
        return update.output

    # -- harness parents ---------------------------------------------------

    async def _inherited_cyber_access(
        self, parent: ChatSession, harness_id: str, model: str
    ) -> str | None:
        """The parent's Codex cyber access, when the child's model offers it.

        A goal on Daybreak Blue would otherwise start children on automatic
        access, which Codex's cybersecurity filter can pause.
        """

        if not parent.harness_session_id:
            return None
        try:
            parent_harness = await self.store.get(
                HarnessSession, parent.harness_session_id
            )
        except NotFoundError:
            # diagnostic-expected: a parent whose harness session is gone has no choice to pass on.
            return None
        options = parent_harness.metadata.get("runtime_options")
        program = (
            options.get("cyber_access_program") if isinstance(options, dict) else None
        )
        if not isinstance(program, str) or program in {"", "automatic"}:
            return None
        child = await self.store.get(HarnessProfile, harness_id)
        option = next(
            (item for item in child.capabilities.model_options if item.model == model),
            None,
        )
        if option is None or program not in (option.cyber_access_programs or []):
            return None
        return program

    async def validate_harness_setting(
        self,
        engagement_id: str,
        provider_profile_id: str,
        model: str,
        max_active: int | None = None,
        reasoning_effort: str | None = None,
        harness_profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Check a harness chat's selected child runtime before a turn uses it."""

        from .chat import ChatConfigurationError, ChatPrivacyError

        if harness_profile_id:
            if provider_profile_id:
                raise ChatConfigurationError("choose one subagent runtime")
            try:
                profile = await self.store.get(HarnessProfile, harness_profile_id)
            except NotFoundError as exc:
                raise ChatConfigurationError(
                    f"subagent harness {harness_profile_id!r} does not exist"
                ) from exc
            if not routable(profile):
                raise ChatConfigurationError(
                    unavailable_detail(profile, f"subagent harness {profile.name!r}")
                )
            if not model or (
                profile.capabilities.models and model not in profile.capabilities.models
            ):
                raise ChatConfigurationError(
                    "choose a model advertised by the subagent harness"
                )
            if (
                not profile.privacy.local_only
                and not profile.privacy.permits_sensitive_data
            ):
                raise ChatPrivacyError(
                    "this subagent harness does not permit project data"
                )
            if self.harness_runtime is None:
                raise ChatConfigurationError("subagent harness runtime is unavailable")
            (
                await self.harness_runtime._validate_harness_privacy(
                    engagement_id, profile, [], allow_remote_mcp=False
                )
            )
            if max_active is not None and subagent_limit(max_active) is None:
                raise ChatConfigurationError("subagent limit is out of range")
            return {
                "harness_profile_id": profile.id,
                "model": model,
                **({"max_active": max_active} if max_active is not None else {}),
                **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
            }

        provider_profile_id = provider_profile_id.strip()
        model = model.strip()
        if not provider_profile_id or not model:
            raise ChatConfigurationError(
                "provider subagents need a provider and a model"
            )
        try:
            provider_profile = await self.store.get(
                ProviderProfile, provider_profile_id
            )
        except NotFoundError as exc:
            raise ChatConfigurationError(
                f"subagent provider {provider_profile_id!r} does not exist"
            ) from exc
        if not routable(provider_profile):
            raise ChatConfigurationError(
                unavailable_detail(
                    provider_profile, f"subagent provider {provider_profile.name!r}"
                )
            )
        if (
            provider_profile.model_allowlist
            and model not in provider_profile.model_allowlist
        ):
            raise ChatConfigurationError(
                f"model {model!r} is not allowed by provider {provider_profile.name!r}"
            )
        if not provider_profile.tools_verified_for(model):
            raise ChatConfigurationError(
                f"subagent model {model!r} has not passed the tool check; verify it "
                "before using it for subagents"
            )
        provider = self.chat.provider_factory(provider_profile)
        (
            await self.chat._enforce_engagement_privacy(
                (await self.store.get(Engagement, engagement_id)), provider
            )
        )
        if (
            not provider.config.local
            and not provider_profile.privacy.permits_sensitive_data
        ):
            raise ChatPrivacyError(
                f"provider {provider_profile.name!r} does not permit project data, so it "
                "cannot run subagents"
            )
        if max_active is not None and subagent_limit(max_active) is None:
            raise ChatConfigurationError(
                f"the subagent limit must be between 1 and {SUBAGENT_LIMIT_CEILING}"
            )
        if reasoning_effort is not None and _known_effort(reasoning_effort) is None:
            raise ChatConfigurationError(
                "subagent effort must be one of " + ", ".join(REASONING_EFFORTS)
            )
        # No key means no limit, so settings saved before limits existed match.
        return {
            "provider_profile_id": provider_profile.id,
            "model": model,
            **({"max_active": max_active} if max_active is not None else {}),
            **(
                {"reasoning_effort": reasoning_effort}
                if reasoning_effort is not None
                else {}
            ),
        }

    async def wait_for(
        self,
        parent_session_id: str,
        ids: list[str] | None,
        mode: str,
        timeout_seconds: float,
        *,
        still_waiting: Callable[[], bool],
    ) -> dict[str, Any]:
        """Wait inside a harness gateway call, bounded, then report.

        When the harness turn ended during the wait nobody reads the result,
        so nothing in it counts as received; the next prompt carries it.
        """

        records = await self.resolve_wait(parent_session_id, ids)
        if not records:
            raise refused_before_execution(
                InvalidToolArguments("there are no subagents to wait for")
            )
        resolved = [item.id for item in records]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        self._harness_waits[parent_session_id] = (
            self._harness_waits.get(parent_session_id, 0) + 1
        )
        try:
            follow_up = False
            while not (await self.wait_satisfied(resolved, mode)) and still_waiting():
                if await follow_up_queued(self.store, parent_session_id):
                    # A queued follow-up is dispatched only once this turn
                    # ends; the subagents keep running.
                    follow_up = True
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                changed = self._changed
                try:
                    # Settles wake the wait; the short poll also covers a change
                    # made by another worker or a missed notification.
                    await asyncio.wait_for(changed.wait(), timeout=min(remaining, 2.0))
                except (
                    asyncio.TimeoutError
                ):  # diagnostic-expected: poll interval elapsed; re-check the children
                    pass
            output = await self.wait_output(
                resolved, harness=True, mark=still_waiting()
            )
            if follow_up:
                output["follow_up_waiting"] = FOLLOW_UP_WAITING_NOTE
            return output
        finally:
            remaining_waits = self._harness_waits.get(parent_session_id, 1) - 1
            if remaining_waits > 0:
                self._harness_waits[parent_session_id] = remaining_waits
            else:
                self._harness_waits.pop(parent_session_id, None)

    async def mark_reported(self, ids: Iterable[str]) -> None:
        """Record that a parent model received these finished reports."""

        for subagent_id in ids:
            try:
                record = await self.get(subagent_id)
            except (
                NotFoundError
            ):  # diagnostic-expected: record deleted with its conversation
                continue
            if (
                record.status not in CHAT_SUBAGENT_TERMINAL_STATUSES
                or record.reported_at is not None
            ):
                continue
            try:
                (
                    await self.store.update(
                        ChatSubagent,
                        record.id,
                        {"reported_at": utc_now()},
                        expected_revision=record.revision,
                    )
                )
            except ConflictError:  # diagnostic-expected: a concurrent settle or report won; a later turn re-checks it
                continue

    async def harness_update(self, parent_session_id: str) -> ParentUpdate:
        """What a harness parent has not received, for its next prompt."""

        return await self.pending_update(parent_session_id)

    @staticmethod
    def harness_report_context(update: ParentUpdate) -> str:
        """Reports and messages a harness has not seen, for its next turn."""

        if not update:
            return ""
        return (
            "\n\nNebula provider subagent reports and messages that arrived after "
            "your last turn:\n" + update_text(update)
        )

    async def harness_turn_settled(
        self,
        parent_session_id: str,
        parent_turn_id: str,
        *,
        stopped: bool,
        failed: bool = False,
    ) -> None:
        """A harness chat turn ended: stop its children if it was stopped or
        failed, and post every finished report now that the conversation is
        idle."""

        if stopped:
            await self.stop_for_parent_turn(parent_turn_id, reason=PARENT_STOPPED_NOTE)
        elif failed:
            await self.stop_for_parent_turn(
                parent_turn_id,
                reason="The delegating response failed, so this subagent was stopped.",
            )
        await self.deliver_pending(parent_session_id)

    async def _steer_harness(self, parent_session_id: str) -> None:
        """Add unread messages and reports to a running harness turn."""

        if self.harness_steer is None or self._harness_waits.get(parent_session_id):
            return
        lock = self._steer_locks.setdefault(parent_session_id, asyncio.Lock())
        async with lock:
            update = await self.pending_update(parent_session_id)
            if not update:
                return
            text = (
                "Nebula subagent update (your subagents sent this while you work):\n"
                + update_text(update)
            )
            try:
                taken = await self.harness_steer(parent_session_id, text)
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.harness_steer_failed",
                    "A subagent update could not be added to the running harness turn.",
                    exc,
                    stage="subagent-deliver",
                )
                return
            if taken:
                (await self.mark_delivered(update))

    # -- lifecycle hooks ---------------------------------------------------

    async def turn_settled(self, turn_id: str) -> None:
        """React after any provider turn stops producing: child or parent side."""

        try:
            # Plain reads after every provider turn: off the runtime writer key.
            with self.store.database.read_only():
                turn = await self.store.get(ChatTurn, turn_id)
                session = await self.store.get(ChatSession, turn.session_id)
                record = await self._for_child_session(session)
        except NotFoundError:  # diagnostic-expected: turn or session deleted before settling; nothing to update
            return
        if record is not None and record.child_turn_id == turn.id:
            try:
                await self._child_settled(record, turn)
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.settle_failed",
                    "Subagent state could not be updated after its response settled.",
                    exc,
                    stage="subagent-settle",
                )
                await self._fail_record(
                    record.id,
                    "Nebula could not record this subagent's result "
                    f"({type(exc).__name__}): {exc}",
                    usage=turn.usage,
                )
            # A child may also supervise its own children. Its parent-facing
            # report and its own descendants' lifecycle are independent.
        if turn.status == ChatTurnStatus.WAITING_CALLBACK:
            await self._resume_waiting_turn(turn)
        elif turn.status in {
            ChatTurnStatus.COMPLETE,
            ChatTurnStatus.FAILED,
            ChatTurnStatus.CANCELLED,
        }:
            await self._stop_unsupervised_children(turn)
            await self.deliver_pending(session.id)

    async def _stop_unsupervised_children(self, turn: ChatTurn) -> None:
        """Stop what a parent response started when it ended without finishing.

        A completed parent keeps its children: their reports post to the
        conversation, and a running goal continues with them. A failed or
        stopped one leaves nobody to supervise them (its goal is paused), so
        they stop now and their reports say why. Parked and restart-
        interrupted parents are not ended and never come here; a failed
        answer the operator can still retry keeps its children like a
        completed one.
        """

        if turn.status == ChatTurnStatus.COMPLETE or _answer_retryable(turn):
            return
        if turn.status == ChatTurnStatus.CANCELLED:
            reason = PARENT_STOPPED_NOTE
        else:
            reason = _bounded(
                "The delegating response failed, so this subagent was stopped"
                + (f": {turn.error}" if turn.error else "."),
                1_000,
            )
        await self.stop_for_parent_turn(turn.id, reason=reason)

    async def _fail_record(
        self, subagent_id: str, error: str, *, usage: ChatTokenUsage | None = None
    ) -> None:
        """Fail a subagent Core lost track of, and tell its parent why."""

        for _ in range(3):
            try:
                record = await self.get(subagent_id)
            except (
                NotFoundError
            ):  # diagnostic-expected: record deleted with its conversation
                return
            if record.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
                return
            try:
                record = await self.store.update(
                    ChatSubagent,
                    record.id,
                    {
                        "status": ChatSubagentStatus.FAILED,
                        "finished_at": utc_now(),
                        "error": _bounded(error, 1_000),
                        **(
                            {"usage": _add_usage(record.usage, usage)}
                            if usage is not None
                            else {}
                        ),
                    },
                    expected_revision=record.revision,
                )
            except (
                ConflictError
            ):  # diagnostic-expected: reread a concurrent update and retry
                continue
            (
                await self._close_child_messages(
                    record, "The subagent failed before reading it."
                )
            )
            self._notify()
            await self._deliver(record)
            return

    async def _close_child_messages(self, record: ChatSubagent, note: str) -> None:
        """A round ended: parent messages it never read and its open question
        are closed with the reason, which the report then carries."""

        (
            await self._mark_messages(
                (
                    await self.messages_for(
                        record.id,
                        ChatSubagentMessageDirection.TO_CHILD,
                        ChatSubagentMessageStatus.PENDING,
                    )
                ),
                ChatSubagentMessageStatus.UNDELIVERED,
                note,
            )
        )
        question = await self.open_question(record.id)
        if question is not None:
            (await self._close_question(question, "The subagent ended before a reply."))

    async def _child_settled(
        self, record: ChatSubagent, turn: ChatTurn, *, deliver: bool = True
    ) -> None:
        """Record what one round's turn did; ``deliver`` hands it on at once.

        Only the record's current turn settles it: a turn a newer round
        replaced has nothing left to say about the record.
        """

        if record.child_turn_id != turn.id:
            return
        if restart_recovery_pending(turn):
            # The turn is the recovery authority. This must hold even when
            # unresolved effects prevent immediate continuation, and even for
            # a late callback from an overlapping Core worker.
            return
        if record.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
            if (
                record.status != ChatSubagentStatus.INTERRUPTED
                or not self._restart_recovery_fenced(record, turn)
            ):
                return
            # A previous binary can finish unwinding after the new Core has
            # fenced this resumed child. Restore the composed record before
            # recording the new worker's actual terminal outcome.
            record = await self._restore_restart_record(record, turn)
        if turn.status == ChatTurnStatus.WAITING_CALLBACK:
            await self._child_paused(record, turn)
            return
        if turn.status == ChatTurnStatus.WAITING_APPROVAL:
            await self._child_waiting_approval(record, turn, deliver=deliver)
            return
        status = _TERMINAL_TURN_STATUS.get(turn.status)
        if status is None:
            return
        # The turn produces no more usage; its settle below charges the rest.
        self._child_goals.pop(turn.id, None)
        result = ""
        if status == ChatSubagentStatus.COMPLETED and turn.final_message_id:
            try:
                result = (
                    await self.store.get(ChatMessage, turn.final_message_id)
                ).content
            except NotFoundError:  # diagnostic-expected: final message deleted; the record keeps an empty report
                result = ""
        error = (
            None
            if status == ChatSubagentStatus.COMPLETED
            else (turn.error or status.value)
        )
        if status == ChatSubagentStatus.STOPPED and self._stopping.get(record.id):
            error = self._stopping[record.id]
        if self.chat.shutting_down and status in {
            ChatSubagentStatus.STOPPED,
            ChatSubagentStatus.INTERRUPTED,
        }:
            if self._stopping.get(record.id):
                # Its stop began before Core did: it does not resume.
                status = ChatSubagentStatus.STOPPED
                error = self._stopping[record.id]
            else:
                status = ChatSubagentStatus.INTERRUPTED
                error = "Core shut down while this subagent was running."
        usage = _add_usage(record.usage, turn.usage)
        unread_note = f"The subagent {status.value} before reading it."
        if (
            status == ChatSubagentStatus.COMPLETED
            and not self.chat.shutting_down
            and (
                await self.messages_for(
                    record.id,
                    ChatSubagentMessageDirection.TO_CHILD,
                    ChatSubagentMessageStatus.PENDING,
                )
            )
        ):
            # The parent wrote while this round was finishing. Its report goes
            # to the parent as a message and the next round takes the unread
            # messages, so neither side loses anything.
            try:
                # Debit the completed turn before advancing the record to its
                # next round, so restart cannot lose the old child identity.
                # Without the debit no round starts: the settle below reports
                # this one and keeps its charge pending.
                (await self._charge_parent_goal(record, turn))
                record = await self._start_round(
                    record, parent_turn_id=None, usage=usage, report=result
                )
            except SubagentRoundSuperseded:  # diagnostic-expected: a stop or another settle owns the record; record this round's outcome
                pass
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.round_start_failed",
                    "Unread parent messages could not start another subagent round.",
                    exc,
                    stage="subagent-message",
                )
                unread_note = _bounded(
                    "Another round could not start for it "
                    f"({type(exc).__name__}): {exc}",
                    1_000,
                )
            else:
                if deliver:
                    await self._deliver(record)
                return
        elif status == ChatSubagentStatus.COMPLETED and await self._goal_continues(
            record
        ):
            try:
                (await self._charge_parent_goal(record, turn))
                await self._start_round(
                    record, parent_turn_id=None, usage=usage, continue_goal=True
                )
            except SubagentRoundSuperseded:  # diagnostic-expected: a stop or another settle owns the record; record this round's outcome
                pass
            except Exception as exc:
                # Its report goes out with the goal still open, so the parent
                # knows the work is not done.
                record_caught_exception(
                    "chat",
                    "chat.subagent.goal_round_start_failed",
                    "A subagent with an open goal could not start another round.",
                    exc,
                    stage="subagent-goal",
                )
            else:
                return
        (await self._close_child_messages(record, unread_note))
        goal_id = await self._ancestor_goal_id(record)
        pending_charge = (
            turn.id if goal_id is not None and turn.usage.total_tokens else None
        )
        try:
            record = await self.store.update(
                ChatSubagent,
                record.id,
                {
                    "status": status,
                    "finished_at": utc_now(),
                    "usage": usage,
                    "result": _report_excerpt(result),
                    "error": _bounded(error, 1_000) if error else None,
                    "pending_goal_charge_turn_id": pending_charge,
                },
                expected_revision=record.revision,
            )
        except ConflictError:  # diagnostic-expected: another settle path already recorded this terminal state
            return
        self._notify()
        (await self._settle_goal_charge(record, turn))
        if deliver:
            await self._deliver(record)
            await self._propagate_descendant_report(record)

    async def _goal_continues(self, record: ChatSubagent) -> bool:
        """Whether a finished round leaves a goal the child should go on with."""

        if (
            record.goal is None
            or record.goal.status != "active"
            or record.goal.continuations >= SUBAGENT_GOAL_CONTINUATIONS
            or self.chat.shutting_down
            or record.id in self._stopping
            or _retracted(record)
        ):
            return False
        goal_id = await self._ancestor_goal_id(record)
        if goal_id is None:
            return True
        try:
            goal = await self.store.get(ChatGoal, goal_id)
        except NotFoundError:  # diagnostic-expected: the parent's goal was removed; nothing drives this one
            return False
        return goal.status == ChatGoalStatus.RUNNING

    async def start_for_supervisor(
        self,
        parent_session_id: str,
        *,
        task: str,
        goal: dict[str, Any],
        name: str | None = None,
        context: str | None = None,
        reasoning_effort: str | None = None,
        capabilities: dict[str, Any] | None = None,
        tier: str | None = None,
        request_id: str,
        supervisor: str = "Butler",
    ) -> ChatSubagent:
        """Start a subagent under a main agent on its supervisor's behalf.

        It is the main agent's subagent: same runtime choice, limits and
        budget as one it started, and its reports go to it. The main agent is
        told about it, so it neither repeats the work nor is surprised by the
        report.
        """

        await self.store.get(ChatSession, parent_session_id)
        turns = await self.store.list_session_entities(
            ChatTurn, parent_session_id, newest_first=True, limit=50
        )
        goals = await self.store.find_entities(
            ChatGoal, {"session_id": parent_session_id}, limit=1
        )
        main_goal = goals[0] if goals else None
        if main_goal is not None and main_goal.status in {
            ChatGoalStatus.DRAFT,
            ChatGoalStatus.PAUSED,
            ChatGoalStatus.BLOCKED,
        }:
            raise ConflictError(
                f"the main goal is {main_goal.status.value}; start or resume it "
                "before giving it a subagent"
            )
        driving = next(
            (
                turn
                for turn in turns
                if main_goal is None
                or main_goal.status != ChatGoalStatus.RUNNING
                or turn.goal_id == main_goal.id
            ),
            None,
        )
        if driving is None:
            raise ConflictError(
                "this chat has not run a turn yet; start it before giving it a subagent"
            )
        # Checked here too: outside goal mode a start may leave the goal out.
        _goal_selection(goal, required=True)
        key = f"supervisor-subagent:{parent_session_id}:{request_id}"
        record = await self.start(
            ToolInvocation(
                engagement_id=driving.engagement_id,
                run_id=driving.id,
                origin=ToolCallOrigin.CHAT,
                chat_session_id=parent_session_id,
                chat_turn_id=driving.id,
                tool_name="start_subagent",
                workspace=Path("."),
                idempotency_key=key,
            ),
            task=task,
            name=name,
            context=context,
            reasoning_effort=reasoning_effort,
            capabilities=capabilities,
            tier=tier,
            goal=goal,
        )
        assert record.goal is not None
        await self._tell_parent(
            record,
            f"{supervisor} started this subagent for you. Its report comes to you. "
            f"Do not repeat its work.\nGoal: {record.goal.objective}",
            key,
        )
        return await self.get(record.id)

    async def edit_goal(
        self,
        parent_session_id: str,
        subagent_id: str,
        *,
        objective: str | None = None,
        completion_criteria: list[str] | None = None,
        expected_goal_revision: int,
        supervisor: str = "Butler",
    ) -> ChatSubagent:
        """Change, or first give, a subagent's goal and have it work on that.

        The goal is open again. A working subagent hears the change before its
        next step; a finished one starts another round. Its main agent is told.
        """

        record = await self._owned(parent_session_id, subagent_id)
        current = record.goal
        revision = current.revision if current is not None else 0
        if revision != expected_goal_revision:
            raise ConflictError(
                "this subagent's goal changed; read it again before editing"
            )
        if objective is None and completion_criteria is None:
            raise ValueError("give a new objective or completion_criteria")
        goal = _goal_selection(
            {
                "objective": objective
                if objective is not None
                else (current.objective if current else None),
                "completion_criteria": completion_criteria
                if completion_criteria is not None
                else (current.completion_criteria if current else None),
            },
            required=True,
        )
        assert goal is not None
        goal = goal.model_copy(update={"revision": revision + 1})
        finished = record.status in CHAT_SUBAGENT_TERMINAL_STATUSES
        if finished:
            goal_id = await self._ancestor_goal_id(record)
            if goal_id is not None:
                main_goal = await self.store.get(ChatGoal, goal_id)
                if main_goal.status != ChatGoalStatus.RUNNING:
                    raise ConflictError(
                        f"the main goal is {main_goal.status.value}, so this finished "
                        "subagent cannot start another round; resume the main goal "
                        "first"
                    )
        if current is None:
            child = await self.store.get(ChatSession, record.child_session_id)
            await revise_latest(
                self.store,
                ChatSession,
                child.id,
                lambda latest: {
                    "metadata": {**latest.metadata, SUBAGENT_GOAL_KEY: True}
                },
            )
        record = await revise_latest(
            self.store, ChatSubagent, record.id, lambda _: {"goal": goal}
        )
        self._notify()
        change = f"{supervisor} changed your goal."
        await self.send_to_child(
            parent_session_id,
            record.id,
            # A new round's prompt states the goal itself.
            change if finished else f"{change}\n\n{_goal_brief(goal)}",
            parent_turn_id=None,
        )
        await self._tell_parent(
            record,
            f"{supervisor} changed this subagent's goal, and it is working on it. "
            f"Its report comes to you.\nGoal: {goal.objective}\nCompletion "
            "criteria:\n" + "\n".join(f"- {item}" for item in goal.completion_criteria),
            f"supervisor-goal-edit:{record.id}:{goal.revision}",
        )
        return await self.get(record.id)

    async def _tell_parent(self, record: ChatSubagent, content: str, key: str) -> None:
        """Send the main agent a note about its subagent, once per ``key``."""

        if await self._existing_message(record, key) is not None:
            return
        await self._add_message(
            record,
            ChatSubagentMessageDirection.TO_PARENT,
            _bounded(content, MESSAGE_CHARACTERS),
            idempotency_key=key,
        )
        await self._deliver(await self.get(record.id))

    async def report_goal_outcome(self, invocation: ToolInvocation) -> dict[str, Any]:
        """Record what a subagent declares about its own goal."""

        record = await self._invoking_child(invocation)
        if record.goal is None:
            raise ToolNotPermitted(
                "this subagent was given no goal", rule="subagents.no_goal"
            )
        criteria = record.goal.completion_criteria
        outcome = invocation.arguments.get("outcome")
        summary = invocation.arguments.get("summary")
        evidence = invocation.arguments.get("evidence") or []
        if (
            outcome not in {"met", "blocked"}
            or not isinstance(summary, str)
            or not summary.strip()
            or not isinstance(evidence, list)
            or not all(isinstance(item, str) and item.strip() for item in evidence)
        ):
            raise refused_before_execution(
                InvalidToolArguments(
                    "report outcome met or blocked, a summary and text evidence"
                )
            )
        if outcome == "met" and len(evidence) != len(criteria):
            raise refused_before_execution(
                InvalidToolArguments(
                    f"met needs one evidence item for each of the {len(criteria)} "
                    "completion criteria, in order"
                )
            )
        if self.active(await self.descendants_for_session(record.child_session_id)):
            raise ToolNotPermitted(
                "wait for your own working subagents before declaring the outcome",
                rule="subagents.goal_children",
            )

        def declare(latest: ChatSubagent) -> dict[str, Any] | None:
            if (
                latest.goal is None
                or latest.child_turn_id != invocation.chat_turn_id
                or latest.status in CHAT_SUBAGENT_TERMINAL_STATUSES
            ):
                raise ToolNotPermitted(
                    "this subagent round has already ended",
                    rule="subagents.round_ended",
                )
            return {
                "goal": latest.goal.model_copy(
                    update={
                        "status": outcome,
                        "summary": _bounded(summary.strip(), 4_000),
                        "evidence": [
                            _bounded(item.strip(), 1_000)
                            for item in evidence[: len(criteria)]
                        ]
                        if outcome == "met"
                        else [],
                    }
                )
            }

        await revise_latest(self.store, ChatSubagent, record.id, declare)
        self._notify()
        return {
            "recorded": True,
            "outcome": outcome,
            "next_action": "Give your final report now. The delegating assistant "
            "receives it with this outcome.",
        }

    async def _propagate_descendant_report(self, record: ChatSubagent) -> None:
        """Tell every ancestor when a nested child settles after its parent."""

        session_id = record.parent_session_id
        seen = {record.child_session_id}
        while session_id not in seen:
            seen.add(session_id)
            session = await self.store.get(ChatSession, session_id)
            ancestor = await self._for_child_session(session)
            if ancestor is None:
                return
            key = f"nebula:descendant-report:{record.id}:round:{record.rounds}"
            if (await self._existing_message(ancestor, key)) is None:
                (
                    await self._add_message(
                        ancestor,
                        ChatSubagentMessageDirection.TO_PARENT,
                        f"Nested subagent {record.name} ({record.id}) {record.status.value}.\n"
                        + (
                            f"Report: {_report_excerpt(_report_body(record), MESSAGE_CHARACTERS - 500)}"
                            if _report_body(record)
                            else "No report was produced."
                        )
                        + (f"\nError: {record.error}" if record.error else ""),
                        idempotency_key=key,
                    )
                )
            await self._deliver(ancestor)
            session_id = ancestor.parent_session_id
        raise ConflictError("subagent supervisor chain is invalid")

    @staticmethod
    def _restart_recovery_marker(record: ChatSubagent) -> dict[str, Any] | None:
        marker = record.parent_request.get("_core_restart_recovery")
        return marker if isinstance(marker, dict) else None

    def _restart_recovery_fenced(self, record: ChatSubagent, turn: ChatTurn) -> bool:
        marker = self._restart_recovery_marker(record)
        return marker is not None and marker.get("child_turn_id") == turn.id

    async def _restore_restart_record(
        self, record: ChatSubagent, turn: ChatTurn
    ) -> ChatSubagent:
        """Restore or fence the subagent side of one resumed child turn.

        ``parent_request`` is an existing cross-version-safe envelope: an old
        binary preserves this marker even if it writes after the new Core. A
        generation gives a recovered terminal report a fresh deterministic ID
        when an earlier false interruption was already posted.
        """

        latest = await self.get(record.id)
        marker = self._restart_recovery_marker(latest) or {}
        generation = marker.get("generation", 0)
        if not isinstance(generation, int) or isinstance(generation, bool):
            generation = 0
        superseded = [
            item
            for item in marker.get("superseded_result_message_ids", [])
            if isinstance(item, str) and item
        ]
        changes: dict[str, Any] = {}
        if latest.status == ChatSubagentStatus.INTERRUPTED:
            if latest.result_message_id and latest.result_message_id not in superseded:
                superseded.append(latest.result_message_id)
            generation += 1
            changes.update(
                {
                    "status": ChatSubagentStatus.RUNNING,
                    "finished_at": None,
                    "usage": _subtract_usage(latest.usage, turn.usage),
                    "result": "",
                    "error": None,
                    "result_message_id": None,
                    "reported_at": None,
                    "pending_goal_charge_turn_id": None,
                }
            )
        elif latest.status != ChatSubagentStatus.RUNNING:
            raise ConflictError(
                f"restart recovery cannot reopen a {latest.status.value} subagent"
            )
        changes["parent_request"] = {
            **latest.parent_request,
            "_core_restart_recovery": {
                "child_turn_id": turn.id,
                "generation": generation,
                "fenced_at": utc_now().isoformat(),
                "superseded_result_message_ids": superseded,
            },
        }
        restored = await self.store.update(
            ChatSubagent,
            latest.id,
            changes,
            expected_revision=latest.revision,
        )
        self._notify()
        return restored

    async def fence_restart_resume(
        self, subagent_id: str, turn: ChatTurn
    ) -> ChatSubagent:
        """Fence a resumed child against a late terminal write by an old Core."""

        return await self._restore_restart_record((await self.get(subagent_id)), turn)

    async def _child_waiting_approval(
        self, record: ChatSubagent, turn: ChatTurn, *, deliver: bool = True
    ) -> None:
        """Give a blocked child back to its supervisor, never the operator.

        The same rule holds when it blocks and when its supervisor's response
        ends later (``deliver_pending``): with no model turn left to decide,
        the child is stopped with that reason instead of waiting forever.
        """

        pending_step = (
            (await self.chat._turn_history(turn))[-1]
            if (await self.chat._turn_history(turn))
            else {}
        )
        tool = str(pending_step.get("name") or "a tool call")
        detail = _step_detail(pending_step.get("arguments"))
        request = tool + (f" ({detail})" if detail else "")
        key = f"nebula:subagent-supervisor-approval:{turn.id}:{turn.approval_id or ''}"
        if (await self._existing_message(record, key)) is None:
            (
                await self._add_message(
                    record,
                    ChatSubagentMessageDirection.TO_PARENT,
                    f"{record.name} is blocked on approval for {request}. "
                    + SUPERVISOR_APPROVAL_INSTRUCTIONS,
                    idempotency_key=key,
                )
            )

        try:
            supervisor = await self.chat.pending_turn(record.parent_session_id)
        except NotFoundError:  # diagnostic-expected: the parent conversation was deleted with its supervisor
            return
        if supervisor is not None:
            if deliver:
                await self._deliver(record)
            return

        # No model turn remains to own the decision. The child provider task is
        # settling on this stack (or has already parked), so cancel its durable
        # turn directly instead of asking stop_provider_turn to cancel and
        # await the current task.
        owned = record.id not in self._stopping
        if owned:
            self._stopping[record.id] = _bounded(
                f"It was blocked on approval for {request} and the delegating "
                "assistant was no longer working to decide, so it was stopped.",
                1_000,
            )
        try:
            cancelled = await self.chat.cancel_turn(turn.id)
            await self._child_settled(
                (await self.get(record.id)), cancelled, deliver=deliver
            )
        finally:
            if owned:
                self._stopping.pop(record.id, None)

    async def _charge_parent_goal(self, record: ChatSubagent, turn: ChatTurn) -> None:
        """Settle a round's goal debit: whatever the accrual left uncharged."""

        goal_id = await self._ancestor_goal_id(record)
        if goal_id is None:
            return
        (await self._true_up_goal_charge(goal_id, record.id, turn))

    async def _settle_goal_charge(self, record: ChatSubagent, turn: ChatTurn) -> None:
        """Debit a finished round without letting a failure hold its report.

        The record keeps ``pending_goal_charge_turn_id`` until the debit
        lands, so a restart repair, or the next round's start, charges it.
        """

        try:
            await self._charge_parent_goal(record, turn)
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.subagent.settle_charge_failed",
                "A finished subagent's usage could not be charged to its goal; the charge stays pending.",
                exc,
                stage="subagent-settle",
            )

    async def _turn_goal_id(self, turn: ChatTurn) -> str | None:
        """The goal a turn works on: its own, or the one its supervisors serve."""

        if turn.goal_id is not None:
            return turn.goal_id
        session = await self.store.get(ChatSession, turn.session_id)
        record = await self._for_child_session(session)
        return await self._ancestor_goal_id(record) if record is not None else None

    async def _ancestor_goal_id(self, record: ChatSubagent) -> str | None:
        """A descendant spends the same goal budget as its root supervisor."""

        seen: set[str] = set()
        while record.id not in seen:
            seen.add(record.id)
            parent_turn = await self._parent_turn(record)
            if parent_turn is not None and parent_turn.goal_id:
                return parent_turn.goal_id
            try:
                parent_session = await self.store.get(
                    ChatSession, record.parent_session_id
                )
            except NotFoundError:
                # diagnostic-expected: a deleted parent has no active goal to charge.
                return None
            parent_record = await self._for_child_session(parent_session)
            if parent_record is None:
                return None
            record = parent_record
        raise ConflictError("subagent supervisor chain is invalid")

    async def _child_goal(self, turn: ChatTurn) -> tuple[str, str | None] | None:
        """The subagent a child turn runs for and the goal its parent serves."""

        cached = self._child_goals.get(turn.id)
        if cached is not None:
            return cached
        if not turn.request_snapshot.get("subagent_child"):
            return None
        try:
            session = await self.store.get(ChatSession, turn.session_id)
        except NotFoundError:  # diagnostic-expected: child conversation deleted mid-turn; nothing to charge
            return None
        record = await self._for_child_session(session)
        if record is None or record.child_turn_id != turn.id:
            return None
        link = (record.id, (await self._ancestor_goal_id(record)))
        self._child_goals[turn.id] = link
        return link

    async def child_goal_id(self, turn: ChatTurn) -> str | None:
        """The goal whose budget a subagent turn spends, if its parent has one."""

        link = await self._child_goal(turn)
        return link[1] if link is not None else None

    async def check_bulk_progress(self, turn: ChatTurn) -> dict[str, Any] | None:
        """Signal a bulk-tier subagent that works long without reporting.

        Called after each provider response of a child turn. Once a round of
        a bulk-tier child has made the operator's bulk check-in number of
        tool calls (Goal models; 0 is off) since it started or last sent
        message_parent, Core records the signal on the subagent and in the
        project's events, where goal monitors (``quiet_subagent``) and Butler
        pick it up. It is a signal, never a limit: nothing is stopped,
        paused, slowed or refused (.codex/rules/no-throttling.md).
        """

        from sqlalchemy import func, select

        from .butler_goal_models import bulk_check_in_threshold, read_goal_models
        from .database import EntityRow
        from .domain import ToolCall

        link = await self._child_goal(turn)
        if link is None:
            return None
        subagent_id, goal_id = link
        try:
            record = await self.get(subagent_id)
        except NotFoundError:  # diagnostic-expected: removed with its conversation
            return None
        if record.status != ChatSubagentStatus.RUNNING:
            return None
        if (record.parent_request.get("tier") or "bulk") != "bulk":
            return None
        previous = record.parent_request.get(BULK_CHECK_IN_KEY)
        if isinstance(previous, dict) and previous.get("child_turn_id") == turn.id:
            return None
        threshold = bulk_check_in_threshold(await read_goal_models(self.store))
        if threshold <= 0:
            return None
        since = turn.created_at
        async with self.store.database.session() as database:
            count = int(
                await database.scalar(
                    select(func.count())
                    .select_from(EntityRow)
                    .where(
                        EntityRow.kind == ToolCall.entity_kind,
                        EntityRow.chat_session_id == record.child_session_id,
                        EntityRow.created_at > since,
                    )
                )
                or 0
            )
        if count < threshold:
            return None
        # A message to the parent restarts the count: the child reported.
        messages = await self.store.find_entities(
            ChatSubagentMessage,
            {
                "subagent_id": record.id,
                "direction": ChatSubagentMessageDirection.TO_PARENT.value,
            },
            engagement_id=record.engagement_id,
            limit=200,
        )
        latest = max((item.created_at for item in messages), default=None)
        if latest is not None and latest > since:
            since = latest
            async with self.store.database.session() as database:
                count = int(
                    await database.scalar(
                        select(func.count())
                        .select_from(EntityRow)
                        .where(
                            EntityRow.kind == ToolCall.entity_kind,
                            EntityRow.chat_session_id == record.child_session_id,
                            EntityRow.created_at > since,
                        )
                    )
                    or 0
                )
            if count < threshold:
                return None
        signal = {
            "child_turn_id": turn.id,
            "tool_calls": count,
            "threshold": threshold,
            "since": since.isoformat(),
            "at": utc_now().isoformat(),
        }
        try:
            (
                await self.store.update(
                    ChatSubagent,
                    record.id,
                    {
                        "parent_request": {
                            **record.parent_request,
                            BULK_CHECK_IN_KEY: signal,
                        }
                    },
                    expected_revision=record.revision,
                )
            )
        except (
            ConflictError
        ):  # diagnostic-expected: a concurrent write; the next step signals
            return None
        try:
            (await self._record_bulk_check_in(record, goal_id, signal))
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.subagent.bulk_check_in_event_failed",
                "A bulk check-in could not be added to the project events.",
                exc,
                stage="subagent-bulk-check-in",
            )
        return signal

    async def _record_bulk_check_in(
        self, record: ChatSubagent, goal_id: str | None, signal: dict[str, Any]
    ) -> None:
        from .butler_oversight import ButlerEventPayload, _append_project_event

        async with self.store.transaction() as transaction:
            await _append_project_event(
                transaction,
                engagement_id=record.engagement_id,
                event_type=BULK_CHECK_IN_EVENT,
                payload=ButlerEventPayload(
                    project_id=record.engagement_id,
                    goal_id=goal_id,
                    session_id=record.parent_session_id,
                    source="core",
                    actor_role="core",
                    summary=(
                        f"Bulk subagent {record.name!r} ({record.id}) made "
                        f"{signal['tool_calls']} tool calls without a report or "
                        "message. It keeps running. Have the delegating agent ask it "
                        "to report what it has (message_subagent) and start the "
                        "remaining work on the deep tier."
                    )[:500],
                    metrics={
                        "subagent_id": record.id,
                        "child_session_id": record.child_session_id,
                        "tool_calls": signal["tool_calls"],
                        "threshold": signal["threshold"],
                        "model": record.model,
                    },
                    verification_state="core_observed",
                ),
                idempotency_key=f"subagent-bulk-check-in:{record.id}:{signal['child_turn_id']}",
                now=utc_now(),
            )

    async def charge_child_usage(self, turn: ChatTurn) -> None:
        """Debit a working child's usage to its parent's goal as it accrues.

        Called after each provider response of a child turn, so the goal's
        token budget bounds its subagents while they run instead of only when
        a round settles. The durable charge per (goal, child turn) holds what
        was debited so far; every accrual, settle and restart repair adds
        only the difference, so none of them charges a token twice.
        """

        link = await self._child_goal(turn)
        if link is None or link[1] is None:
            return
        (await self._true_up_goal_charge(link[1], link[0], turn))

    async def _true_up_goal_charge(
        self, goal_id: str, subagent_id: str, turn: ChatTurn
    ) -> None:
        """Add what ``turn`` used and has not been charged yet to its goal.

        Subagents that finish together all debit one goal record. A debit
        that loses to another writer reads again and charges the rest; after
        ``REVISE_ATTEMPTS`` losses it locks the goal, so it cannot lose.
        """

        charge_id = str(
            uuid5(NAMESPACE_URL, f"nebula:chat-goal-charge:{goal_id}:{turn.id}")
        )
        paused: ChatGoal | None = None
        for _ in range(REVISE_ATTEMPTS):
            try:
                paused = await self._debit_goal(
                    goal_id,
                    charge_id,
                    subagent_id,
                    turn,
                    read=self.store.get,
                    begin=self.store.transaction,
                )
                break
            except ConflictError:  # diagnostic-expected: a concurrent debit or goal write won; reread and charge the rest
                await asyncio.sleep(0)
        else:
            from .butler_oversight import project_stream_id

            async with self.store.transaction(immediate=True) as transaction:
                # The lock order of revise_latest and of goal transitions:
                # shared rows, the project's event stream, then the goal.
                await transaction.lock_shared_rows()
                await transaction.lock_operation_stream(
                    project_stream_id(turn.engagement_id)
                )
                paused = await self._debit_goal(
                    goal_id,
                    charge_id,
                    subagent_id,
                    turn,
                    read=transaction.get_locked,
                    begin=lambda: nullcontext(transaction),
                )
        if paused is not None:
            (await self.stop_goal_subagents_soon(paused, GOAL_BUDGET_STOP_NOTE))

    @staticmethod
    async def _debit_goal(
        goal_id: str,
        charge_id: str,
        subagent_id: str,
        turn: ChatTurn,
        *,
        read: Callable[..., Awaitable[Any]],
        begin: Callable[[], AbstractAsyncContextManager[StoreTransaction]],
    ) -> ChatGoal | None:
        """Write one debit; returns the goal when its budget paused it."""

        try:
            goal: ChatGoal = await read(ChatGoal, goal_id)
        except NotFoundError:  # diagnostic-expected: the parent goal was removed
            return None
        try:
            charge: ChatGoalUsageCharge | None = await read(
                ChatGoalUsageCharge, charge_id
            )
        except NotFoundError:  # diagnostic-expected: this turn's first debit
            charge = None
        try:
            record: ChatSubagent | None = await read(ChatSubagent, subagent_id)
        except NotFoundError:  # diagnostic-expected: record deleted with its conversation; the debit still stands
            record = None
        clear_pending = (
            record is not None and record.pending_goal_charge_turn_id == turn.id
        )
        delta = _subtract_usage(
            turn.usage, charge.usage if charge is not None else ChatTokenUsage()
        )
        charged = delta == ChatTokenUsage()
        if charged and not clear_pending:
            return None
        combined = _add_usage(goal.usage, delta)
        changes: dict[str, Any] = {"usage": combined}
        exhausted = (
            not charged
            and goal.status == ChatGoalStatus.RUNNING
            and goal.token_budget is not None
            and combined.total_tokens >= goal.token_budget
        )
        if exhausted:
            paused_at = utc_now()
            changes.update(
                {
                    "status": ChatGoalStatus.PAUSED,
                    "paused_at": paused_at,
                    "active_since": None,
                    "elapsed_seconds": goal.active_elapsed_seconds(paused_at),
                    "blocked_reason": GOAL_BUDGET_SUBAGENT_NOTE,
                }
            )
        async with begin() as transaction:
            if not charged:
                # The goal first: every debit of one goal queues on its row
                # before it writes its own charge.
                await transaction.update(
                    ChatGoal, goal.id, changes, expected_revision=goal.revision
                )
                if charge is None:
                    await transaction.add(
                        ChatGoalUsageCharge(
                            id=charge_id,
                            engagement_id=turn.engagement_id,
                            goal_id=goal.id,
                            subagent_id=subagent_id,
                            child_turn_id=turn.id,
                            usage=turn.usage,
                        )
                    )
                else:
                    await transaction.update(
                        ChatGoalUsageCharge,
                        charge.id,
                        {"usage": turn.usage},
                        expected_revision=charge.revision,
                    )
            if clear_pending and record is not None:
                await transaction.update(
                    ChatSubagent,
                    record.id,
                    {"pending_goal_charge_turn_id": None},
                    expected_revision=record.revision,
                )
        return goal if exhausted else None

    async def stop_goal_subagents_soon(self, goal: ChatGoal, reason: str) -> None:
        """Stop a goal's running subagents once its budget has paused it.

        The pause is found while a turn records usage, often one of these
        children, and stopping awaits their tasks, so it runs as its own task.
        """

        if not self.active((await self.descendants_for_session(goal.session_id))):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # diagnostic-expected: no event loop means no subagent task runs in this process
            return
        self.start_background(
            self._stop_goal_subagents(goal.id, goal.session_id, reason),
            event_code="chat.subagent.goal_stop",
            failure_message="A paused goal's subagents could not be stopped.",
            name=f"nebula-goal-subagent-stop-{goal.id}",
        )

    @property
    def background_tasks(self) -> set[asyncio.Task[Any]]:
        """Stops running as their own tasks; shutdown waits for them."""

        return set(self._background)

    def start_background(
        self,
        work: Coroutine[Any, Any, Any],
        *,
        event_code: str,
        failure_message: str,
        name: str,
    ) -> None:
        """Run a subagent stop as a task that ``ChatService.shutdown`` settles."""

        task = create_diagnostic_task(
            work,
            feature="chat",
            event_code=event_code,
            failure_message=failure_message,
            name=name,
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def finish_goal_budget_stops(self, *, harness_children: bool = True) -> None:
        """Stop what a goal's token budget should have stopped before a restart.

        The pause is saved first and the stop runs after it, so a shutdown or
        crash in between leaves the goal's subagents running or waiting.
        """

        owed: list[ChatSubagent] = []
        async for record in self.store.iter_readable_entities(
            ChatSubagent, {"status": ChatSubagentStatus.RUNNING.value}
        ):
            if not harness_children and record.harness_profile_id is not None:
                continue
            try:
                goal_id = await self._ancestor_goal_id(record)
                if goal_id is None:
                    continue
                goal = await self.store.get(ChatGoal, goal_id)
            except (ConflictError, NotFoundError):
                # diagnostic-expected: the goal or its chain is gone; the
                # ordinary restart pass settles this subagent
                continue
            if (
                goal.status == ChatGoalStatus.PAUSED
                and goal.token_budget is not None
                and (goal.blocked_reason or "").startswith(_GOAL_BUDGET_PAUSES)
            ):
                owed.append(record)
        # Each failure is recorded and leaves the others to stop.
        await self.stop_many(owed, reason=GOAL_BUDGET_STOP_NOTE)

    async def _stop_goal_subagents(
        self, goal_id: str, session_id: str, reason: str
    ) -> None:
        records = []
        for record in self.active((await self.descendants_for_session(session_id))):
            parent_turn = await self._parent_turn(record)
            if parent_turn is None or (await self._ancestor_goal_id(record)) != goal_id:
                continue
            records.append(record)
        await self.stop_many(records, reason=reason)

    async def _child_paused(self, record: ChatSubagent, turn: ChatTurn) -> None:
        """A subagent paused on its question: resume it if the answer is
        already there, otherwise hand the question to its parent."""

        wait = await self.pending_wait(turn)
        if wait is None or not isinstance(wait.get("reply_to"), str):
            return
        if await self.wait_ready(wait):
            await self._resume_waiting_turn(turn)
            return
        await self._deliver(record)

    async def _parent_backend_now(self, record: ChatSubagent) -> ChatBackend:
        """The runtime the parent conversation's next turn runs on.

        ``record.parent_backend`` is only the parent's runtime when this
        subagent started. Whether a report must be posted for a provider's
        history or handed to a harness prompt, and whether a running parent
        can be steered, depends on the conversation's runtime now, including
        a switch already accepted and waiting for the chat to become idle.
        """

        try:
            session = await self.store.get(ChatSession, record.parent_session_id)
        except NotFoundError:  # diagnostic-expected: parent conversation deleted; its recorded runtime is all that is left
            return record.parent_backend
        pending = session.metadata.get("pending_runtime_switch")
        binding = pending.get("binding") if isinstance(pending, dict) else None
        if (
            isinstance(binding, dict)
            and isinstance(pending, dict)
            and pending.get("status") != "needs_review"
        ):
            target = binding.get("backend")
            if target in {backend.value for backend in ChatBackend} or isinstance(
                target, ChatBackend
            ):
                return ChatBackend(target)
        return session.backend

    async def _parent_turn(
        self, record: ChatSubagent, turn_id: str | None = None
    ) -> ChatTurn | None:
        try:
            return await self.store.get(ChatTurn, turn_id or record.parent_turn_id)
        except NotFoundError:  # diagnostic-expected: parent turn deleted; delivery falls back to the session
            return None

    async def _deliver(self, record: ChatSubagent) -> None:
        """Hand the parent what this subagent has for it.

        A parent waiting on its subagents resumes; a running harness is
        steered; an idle conversation gets it posted. A working provider parent
        receives it before its next step.
        """

        self._notify()
        if record.parent_session_id in self._held_deliveries:
            # stop_many delivers everything this parent has once, when done.
            return
        if record.status in CHAT_SUBAGENT_TERMINAL_STATUSES:
            (await self._settle_goal_time(record.parent_session_id))
        try:
            pending = await self.chat.pending_turn(record.parent_session_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: parent conversation deleted; nobody is left to tell
            return
        if pending is None:
            await self.deliver_pending(record.parent_session_id)
        elif pending.status == ChatTurnStatus.WAITING_CALLBACK:
            await self._resume_waiting_turn(pending)
        elif pending.backend == ChatBackend.HARNESS:
            # Steer only a running harness turn, whatever ran at spawn time.
            await self._steer_harness(record.parent_session_id)

    async def wake_after_hold(self, engagement_id: str) -> None:
        """Deliver what a released hold deferred in one project.

        Reports are delivered to their parents, and turns whose subagent
        wait became ready while the project was held resume. Each step
        fails alone; a later delivery or restart pass repeats it.
        """

        parents = {
            message.parent_session_id
            for message in await self.store.find_entities(
                ChatSubagentMessage,
                {
                    "direction": ChatSubagentMessageDirection.TO_PARENT.value,
                    "status": ChatSubagentMessageStatus.PENDING.value,
                },
                engagement_id=engagement_id,
            )
        }
        waiting = await self.store.find_entities(
            ChatTurn,
            {"status": ChatTurnStatus.WAITING_CALLBACK.value},
            engagement_id=engagement_id,
        )
        steps = [
            lambda parent=parent: self.deliver_pending(parent)
            for parent in sorted(parents)
        ]
        steps += [lambda turn=turn: self._resume_waiting_turn(turn) for turn in waiting]
        for step in steps:
            try:
                await step()
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.hold_release_wake_failed",
                    "Subagent work deferred by a project hold could not resume; a later delivery retries it.",
                    exc,
                    stage="subagent-deliver",
                )

    async def _resume_waiting_turn(self, turn: ChatTurn) -> None:
        """Resume a parent or subagent turn whose subagent wait is satisfied."""

        try:
            latest = await self.store.get(ChatTurn, turn.id)
        except (
            NotFoundError
        ):  # diagnostic-expected: the turn was deleted with its conversation
            return
        wait = await self.pending_wait(latest)
        if wait is None or not (
            (await self.wait_ready(wait))
            or (await self.chat._goal_time_wait_due(latest, utc_now()))
            or self.chat._callback_stall_wake_due(
                latest, (await self.chat._turn_history(latest))[-1]
            )
            or self.chat._follow_up_wake_due(
                latest, (await self.chat._turn_history(latest))[-1]
            )
        ):
            return
        if await is_held(self.store, latest.engagement_id, latest.session_id):
            # The turn keeps waiting; releasing the hold resumes it.
            return
        # Subagents that finish together each deliver, and each delivery tries
        # this resume. Awaits separate the check from the start, so a delivery
        # already resuming this turn owns it until its start returns.
        if latest.id in self._resuming_turns or self.chat.has_active_provider_turn(
            latest.id
        ):
            return
        self._resuming_turns.add(latest.id)
        try:
            if await self.chat._stop_turn_of_cancelled_goal(latest):
                return
            (
                await self.chat.start_provider_turn(
                    (await self.chat.prepare_resume(latest.id))
                )
            )
        except Exception as exc:
            if await self._continuation_owns(latest.id, exc):
                # A continuation that started another way (an operator's
                # Resume, say) won the race: this resume lost, nothing failed.
                return
            record_caught_exception(
                "chat",
                "chat.subagent.parent_resume_failed",
                "A paused response could not resume after its subagent wait ended.",
                exc,
                stage="subagent-deliver",
            )
            await self._fail_unresumable(latest, exc)
        finally:
            self._resuming_turns.discard(latest.id)

    async def _continuation_owns(self, turn_id: str, exc: Exception) -> bool:
        """Whether a resume that refused with a conflict lost to a continuation.

        Decided from fresh execution state, not the error text: a runtime in
        this process, or a claim on the turn row, means the turn is running.
        """

        from .chat import ChatHistoryConflict

        if not isinstance(exc, ChatHistoryConflict):
            return False
        if self.chat.has_active_provider_turn(turn_id):
            return True
        try:
            latest = await self.store.get(ChatTurn, turn_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: the turn was deleted with its conversation
            return False
        return latest.execution_claim_id is not None

    async def _fail_unresumable(self, turn: ChatTurn, exc: Exception) -> None:
        """Fail a waiting turn visibly instead of leaving it parked forever.

        Nothing retries the resume once the wait is satisfied, and the
        operator's own Resume repeats the same failure. A failed parent frees
        the conversation for a new message and lets the reports post now; a
        failed subagent reports the failure to its parent.
        """

        try:
            latest = await self.store.get(ChatTurn, turn.id)
            session = await self.store.get(ChatSession, latest.session_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: the turn was deleted with its conversation
            return
        if (
            latest.status != ChatTurnStatus.WAITING_CALLBACK
            or latest.execution_claim_id is not None
        ):
            return
        record = await self._for_child_session(session)
        child = record is not None and record.child_turn_id == latest.id
        reason = (
            "The parent's reply arrived but this subagent could not resume"
            if child
            else "Subagent reports are ready but the response could not resume"
        )
        try:
            latest = await self.store.update(
                ChatTurn,
                latest.id,
                {
                    "status": ChatTurnStatus.FAILED,
                    "error": _bounded(f"{reason} ({type(exc).__name__}): {exc}", 1_000),
                },
                expected_revision=latest.revision,
            )
        except (
            ConflictError
        ):  # diagnostic-expected: another worker took the turn over; its state stands
            return
        # It failed while parked, so admission release never saw it end.
        (await self.chat._settle_admission(latest.id))
        # Before the held reports post, so the note follows the message the
        # failed turn was answering.
        (await self.chat.record_turn_outcome(latest.id))
        if child and record is not None:
            await self._child_settled((await self.get(record.id)), latest)
        else:
            # Children it still had running would otherwise work on with
            # nobody to report to.
            await self._stop_unsupervised_children(latest)
            # The goal this turn served has nothing running for it now. Like
            # any other failed response it pauses with the reason, instead of
            # claiming to run until a later report happens to continue it.
            (
                await self.chat._pause_running_session_goal(
                    latest.session_id,
                    _bounded(
                        f"{reason} ({type(exc).__name__}): {exc}. Resume the goal to "
                        "continue with the delivered reports.",
                        1_000,
                    ),
                )
            )
            await self.deliver_pending(latest.session_id)

    async def pending_wait(self, turn: ChatTurn) -> dict[str, Any] | None:
        history = await self.chat._turn_history(turn)
        if turn.status != ChatTurnStatus.WAITING_CALLBACK or not history:
            return None
        wait = history[-1].get("subagent_wait")
        return wait if isinstance(wait, dict) else None

    async def deliver_pending(self, parent_session_id: str) -> None:
        """The parent conversation is idle: stop children blocked on a
        decision it can no longer make, close questions it cannot answer,
        post what it has not received, and let a running goal pick it up."""

        try:
            # pending_turn reads off the writer key itself and may then write
            # reconciled tool bookkeeping, so it is not wrapped read-only here.
            if (await self.chat.pending_turn(parent_session_id)) is not None:
                return
        except (
            NotFoundError
        ):  # diagnostic-expected: parent conversation deleted; nothing to post into
            return
        await self._release_blocked_children(parent_session_id)
        (await self._settle_goal_time(parent_session_id))
        await self._close_questions(parent_session_id)
        records = await self.for_session(parent_session_id)
        posted: list[ChatSubagent] = []
        for record in records:
            if (
                record.status not in CHAT_SUBAGENT_TERMINAL_STATUSES
                or record.result_message_id is not None
                or _retracted(record)
            ):
                continue
            try:
                (await self._post_result(record))
                posted.append(record)
            except Exception as exc:
                # Unposted, the report stays unreceived, so it reaches the
                # parent before its next step or in its next prompt instead.
                record_caught_exception(
                    "chat",
                    "chat.subagent.result_post_failed",
                    "A subagent report could not be added to the conversation.",
                    exc,
                    stage="subagent-deliver",
                )
        with self.store.database.read_only():
            pending = await self.store.find_entities(
                ChatSubagentMessage,
                {
                    "parent_session_id": parent_session_id,
                    "direction": ChatSubagentMessageDirection.TO_PARENT.value,
                    "status": ChatSubagentMessageStatus.PENDING.value,
                },
            )
        messages = [item for item in pending if item.posted_message_id is None]
        posted_messages: list[ChatSubagentMessage] = []
        retracted = {item.id for item in records if _retracted(item)}
        for message in messages:
            if message.subagent_id in retracted:
                (
                    await self._mark_messages(
                        [message], ChatSubagentMessageStatus.UNDELIVERED, RETRACTED_NOTE
                    )
                )
                continue
            try:
                (await self._post_message(message))
                posted_messages.append(message)
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.message_post_failed",
                    "A subagent message could not be added to the conversation.",
                    exc,
                    stage="subagent-deliver",
                )
        if not posted and not posted_messages:
            return
        # A failure or a message may need the goal's attention now; plain
        # reports wait until every subagent has finished.
        urgent = bool(posted_messages) or any(
            item.status != ChatSubagentStatus.COMPLETED for item in posted
        )
        if urgent or not self.active((await self.for_session(parent_session_id))):
            trigger = (
                posted[-1]
                if posted
                else (await self.get(posted_messages[-1].subagent_id))
            )
            await self._continue_goal(trigger)

    async def _settle_goal_time(self, parent_session_id: str) -> None:
        """A subagent finished: close the goal's active time if nothing works."""

        from .chat_goals import ChatGoalService

        with self.store.database.read_only():
            session = await self.store.get(ChatSession, parent_session_id)
            seen: set[str] = set()
            while is_subagent_session(session):
                if session.id in seen or not session.parent_session_id:
                    raise ConflictError("subagent supervisor chain is invalid")
                seen.add(session.id)
                session = await self.store.get(ChatSession, session.parent_session_id)
        (await ChatGoalService(self.store).settle_active_time(session.id))

    async def _release_blocked_children(self, parent_session_id: str) -> None:
        """Stop children still blocked on approval now that no supervisor runs.

        A child that blocked while its supervisor worked was handed to it; if
        that response ended without acting, the child would otherwise wait
        forever, holding a running-at-once slot and the goal. Their reports
        are posted by the caller in the same pass.
        """

        for record in self.active((await self.for_session(parent_session_id))):
            turn = await self._child_turn(record)
            if (
                turn is None
                or turn.status != ChatTurnStatus.WAITING_APPROVAL
                or self.chat.has_active_provider_turn(turn.id)
            ):
                continue
            try:
                await self._child_waiting_approval(record, turn, deliver=False)
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.blocked_release_failed",
                    "A subagent blocked on approval could not be stopped after its "
                    "supervisor's response ended.",
                    exc,
                    stage="subagent-deliver",
                )

    async def _close_questions(self, parent_session_id: str) -> None:
        """Release subagents waiting on a parent that can no longer answer."""

        with self.store.database.read_only():
            messages = await self.store.find_entities(
                ChatSubagentMessage,
                {
                    "parent_session_id": parent_session_id,
                    "direction": ChatSubagentMessageDirection.TO_PARENT.value,
                },
            )
        for message in messages:
            if not message.awaiting_reply:
                continue
            (await self._close_question(message, PARENT_IDLE_NOTE))
            try:
                record = await self.get(message.subagent_id)
            except (
                NotFoundError
            ):  # diagnostic-expected: record deleted with its conversation
                continue
            turn = await self._child_turn(record)
            if turn is not None:
                await self._resume_waiting_turn(turn)

    async def _append_to_parent(
        self,
        record: ChatSubagent,
        message_id: str,
        content: str,
        metadata: dict[str, Any],
        *,
        usage: ChatTokenUsage | None = None,
        updates: MaybeAsync[[Any], object],
    ) -> None:
        # Compaction, naming and turn bookkeeping save the parent conversation
        # while a report is prepared. The report is placed again on the
        # conversation's newest revision, so it is posted now rather than
        # left for recovery; its fixed message id keeps it posted once.
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            session = await self.store.get(ChatSession, record.parent_session_id)
            messages = await self.chat.session_messages(session.id)
            sequence = (
                max(
                    [item.sequence for item in messages]
                    + [int(session.metadata.get("last_sequence") or 0)]
                )
                + 1
            )
            message = ChatMessage(
                id=message_id,
                engagement_id=record.engagement_id,
                session_id=session.id,
                sequence=sequence,
                role=ChatRole.ASSISTANT,
                content=content,
                provider_profile_id=session.provider_profile_id,
                model=session.model,
                usage=usage or ChatTokenUsage(),
                metadata={
                    "subagent_id": record.id,
                    "subagent_name": record.name,
                    "child_session_id": record.child_session_id,
                    **metadata,
                },
            )
            try:
                async with self.store.transaction() as transaction:
                    (
                        await transaction.update(
                            ChatSession,
                            session.id,
                            {
                                "metadata": {
                                    **session.metadata,
                                    "message_count": sequence,
                                    "last_sequence": sequence,
                                }
                            },
                            expected_revision=session.revision,
                        )
                    )
                    (await transaction.add(message))
                    await call_async(updates, transaction)
                return
            except RevisionConflict:
                # diagnostic-expected: only a moved conversation is retried;
                # a conflict on another record, or the last loss, is raised.
                if attempt == REVISE_ATTEMPTS or (
                    (await self.store.get(ChatSession, session.id)).revision
                    == session.revision
                ):
                    raise

    async def _post_result(self, record: ChatSubagent) -> None:
        marker = self._restart_recovery_marker(record)
        recovered_generation = (
            marker.get("generation")
            if marker is not None
            and marker.get("child_turn_id") == record.child_turn_id
            and isinstance(marker.get("generation"), int)
            and not isinstance(marker.get("generation"), bool)
            else 0
        )
        heading = {
            ChatSubagentStatus.COMPLETED: "Subagent finished",
            ChatSubagentStatus.FAILED: "Subagent failed",
            ChatSubagentStatus.STOPPED: "Subagent stopped",
            ChatSubagentStatus.INTERRUPTED: "Subagent interrupted",
        }.get(record.status, "Subagent update")
        if recovered_generation and record.status == ChatSubagentStatus.COMPLETED:
            heading = "Subagent recovered and finished"
        finished = record.finished_at or utc_now()
        # Round one keeps the id posted before rounds existed.
        key = (
            f"nebula:subagent-result:{record.id}"
            + (f":recovery:{recovered_generation}" if recovered_generation else "")
            + (f":round:{record.rounds}" if record.rounds > 1 else "")
        )
        message_id = str(uuid5(NAMESPACE_URL, key))
        # A provider parent reads the post from its history; a harness gets
        # the report in its next prompt instead.
        parent_backend = await self._parent_backend_now(record)
        reported: dict[str, Any] = (
            {"reported_at": utc_now()}
            if record.reported_at is None and parent_backend == ChatBackend.PROVIDER
            else {}
        )
        if parent_backend != record.parent_backend:
            # The chat switched runtime since this child started. Record where
            # its report goes now: ``_reported`` treats a posted result as read
            # only for a provider parent, so a stale provider value would keep
            # the report from a harness parent's next prompt.
            reported["parent_backend"] = parent_backend
        (
            await self._append_to_parent(
                record,
                message_id,
                f"{heading}: {record.name}\n\n{(await self._report_text(record))}",
                {
                    "kind": "subagent_result",
                    "subagent_status": record.status.value,
                    "subagent_round": record.rounds,
                    "recovered_after_core_restart": bool(recovered_generation),
                    "elapsed_seconds": max(
                        0.0, (finished - record.started_at).total_seconds()
                    ),
                },
                usage=record.usage,
                updates=lambda transaction: transaction.update(
                    ChatSubagent,
                    record.id,
                    {"result_message_id": message_id, **reported},
                    expected_revision=record.revision,
                ),
            )
        )

    async def _report_text(self, record: ChatSubagent) -> str:
        """A finished subagent's report, with exactly what went wrong."""

        parts = [
            _goal_outcome_text(record),
            record.result or ("" if record.error else "No report was produced."),
        ]
        if record.error:
            parts.append(f"Error: {record.error}")
        details = _failure_lines(
            {"status": record.status.value, **(await self._report_details(record))}
        )
        if details:
            parts.append("\n".join(details))
        return "\n\n".join(part for part in parts if part)

    async def _post_message(self, message: ChatSubagentMessage) -> None:
        record = await self.get(message.subagent_id)
        latest = await self.store.get(ChatSubagentMessage, message.id)
        if latest.posted_message_id is not None:
            return
        heading = (
            "Question from subagent"
            if latest.expects_reply
            else "Message from subagent"
        )
        note = _parent_note(latest)
        suffix = f"\n\n({note})" if note else ""
        posted_id = str(uuid5(NAMESPACE_URL, f"nebula:subagent-message:{latest.id}"))
        # A provider parent reads it from its history from now on; a harness
        # still receives it at the start of its next turn.
        delivered = (
            {
                "status": ChatSubagentMessageStatus.DELIVERED,
                "delivered_at": utc_now(),
            }
            if (await self._parent_backend_now(record)) == ChatBackend.PROVIDER
            else {}
        )
        (
            await self._append_to_parent(
                record,
                posted_id,
                f"{heading} {record.name}:\n\n{latest.content}{suffix}",
                {
                    "kind": "subagent_message",
                    "subagent_message_id": latest.id,
                    "question": latest.expects_reply,
                },
                updates=lambda transaction: transaction.update(
                    ChatSubagentMessage,
                    latest.id,
                    {"posted_message_id": posted_id, **delivered},
                    expected_revision=latest.revision,
                ),
            )
        )

    async def _continue_goal(self, record: ChatSubagent) -> None:
        """Let a running goal pick up what arrived after its reply."""

        from .chat import (
            ChatCompletionRequest,
            ChatHistoryConflict,
            ChatRequestMessage,
            GoalBudgetConfigurationError,
        )
        from .chat_schedules import ChatScheduleService

        parent_turn = await self._parent_turn(record)
        if parent_turn is None or not parent_turn.goal_id:
            return
        try:
            goal = await self.store.get(ChatGoal, parent_turn.goal_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: goal removed; there is nothing to continue
            return
        if goal.status != ChatGoalStatus.RUNNING or goal.execution_claim_id is not None:
            return
        try:
            # The goal continues on the conversation's CURRENT main runtime.
            # ``record.parent_backend`` is the parent's runtime when the
            # subagent started; the operator may have switched the chat since
            # (provider -> harness or back). Settle a pending switch first,
            # like every other goal dispatch, then route by what it selected.
            session = await self.chat.runtime_switcher.settle(record.parent_session_id)
            if session is None:
                # A runtime switch is pending: the chat is busy (its running
                # turn receives the reports) or the switch needs review. Every
                # goal dispatch waits the same way.
                return
            if session.backend == ChatBackend.HARNESS:
                if self.harness_runtime is not None:
                    await self.harness_runtime.dispatch_running_goal(
                        record.parent_session_id,
                        "Subagent reports are ready. Review them and continue the active Nebula goal.",
                    )
                return
            # Like every turn Core starts for a goal, this one runs with what
            # the operator last chose: model, effort, tools, MCP servers, SSH
            # hosts, hooks, subagents and agent messaging. The conversation
            # holds those choices; neither the child's copy of its first
            # parent's request nor the parent turn's provider (which may be
            # from before a runtime switch) does. Provider and model are taken
            # together from the conversation, never mixed with a turn's.
            settings = await ChatScheduleService(self.store).turn_settings(session.id)
            prepared = await self.chat.prepare_async(
                ChatCompletionRequest(
                    provider_id=session.provider_profile_id,
                    engagement_id=record.engagement_id,
                    session_id=record.parent_session_id,
                    goal_id=goal.id,
                    model=session.model,
                    reasoning_effort=settings.reasoning_effort,
                    messages=[
                        ChatRequestMessage(
                            role=ChatRole.USER,
                            content=SUBAGENT_REPORTS_INSTRUCTION,
                        )
                    ],
                    include_knowledge=False,
                    tools_enabled=settings.tools_enabled,
                    mcp_server_ids=settings.mcp_server_ids,
                    ssh_environment_ids=settings.ssh_environment_ids,
                    hook_ids=settings.hook_ids,
                    allow_subagents=settings.allow_subagents,
                    allow_agent_messaging=settings.allow_agent_messaging,
                    max_active_subagents=settings.max_active_subagents,
                    allow_cloud_tool_results=settings.allow_cloud_tool_results,
                    stream=True,
                )
            )
            (await self.chat.start_provider_turn(prepared))
        except ChatHistoryConflict:
            # diagnostic-expected: an operator message or another goal
            # continuation started first; losing that race is the intended
            # outcome, and the reports reach whichever turn won.
            return
        except GoalBudgetConfigurationError:
            # diagnostic-expected: prepare paused the goal with its budget
            # reason; resuming it later delivers the waiting reports.
            return
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.subagent.goal_continue_failed",
                "Subagent reports arrived but the running goal could not continue.",
                exc,
                stage="subagent-deliver",
            )
            # Pausing says why on the goal; resuming it later delivers the
            # reports and messages that are still waiting.
            (
                await self.chat._pause_running_session_goal(
                    record.parent_session_id,
                    _bounded(
                        "Subagent reports arrived but the goal could not continue "
                        f"({type(exc).__name__}): {exc}",
                        1_000,
                    ),
                )
            )

    async def reconcile_after_restart(self, *, preserve_graceful: bool = False) -> None:
        """Reconcile child turns before deciding whether their rounds finished."""

        # First, so no restart recovery resumes a subagent its goal can no
        # longer pay for. The harness runtime starts after the first pass.
        await self.finish_goal_budget_stops(harness_children=not preserve_graceful)
        # Settlement, delivery, and goal charging are separate durable writes.
        # Re-run them for terminal children so a crash between those writes is
        # repaired without duplicating a message or usage debit.
        # Only readable records, and each fails alone: one bad row must not
        # keep Core from starting or the other rounds from settling.
        records = list(
            [item async for item in self.store.iter_readable_entities(ChatSubagent)]
        )
        child_session_ids = {record.child_session_id for record in records}
        pending_parent_ids = {
            message.parent_session_id
            async for message in self.store.iter_readable_entities(
                ChatSubagentMessage,
                {
                    "direction": ChatSubagentMessageDirection.TO_PARENT.value,
                    "status": ChatSubagentMessageStatus.PENDING.value,
                },
            )
        }
        recovering_turn_ids, busy_session_ids = await self._restart_repair_hints()
        delivered_pending_parents: set[str] = set()
        for record in records:
            if record.status not in CHAT_SUBAGENT_TERMINAL_STATUSES:
                continue
            # Repaired by an earlier pass of this process and unchanged
            # since: its own writes are done and its parent was delivered
            # to. The parent gets one more delivery only while a message to
            # it is pending.
            if self._restart_repaired.get(record.id) == record.revision and (
                record.parent_session_id not in pending_parent_ids
                or record.parent_session_id in delivered_pending_parents
            ):
                delivered_pending_parents.add(record.parent_session_id)
                continue
            # Only an interrupted child whose turn may still own a restart
            # recovery has to be restored; the indexed turn columns name
            # every such turn without reading any turn.
            restorable = (
                record.status == ChatSubagentStatus.INTERRUPTED
                and record.child_turn_id in recovering_turn_ids
            )
            # A posted root-child report with no unfinished goal charge or
            # message has nothing to repair. Replaying delivery for every such
            # historical child scans all siblings repeatedly on large stores.
            # Nested children still need ancestor propagation. An interrupted
            # child's parent is also delivered to while it has an unfinished
            # turn, once per parent.
            if (
                not restorable
                and record.result_message_id is not None
                and record.pending_goal_charge_turn_id is None
                and record.parent_session_id not in child_session_ids
                and (
                    record.parent_session_id in delivered_pending_parents
                    or (
                        record.parent_session_id not in pending_parent_ids
                        and (
                            record.status != ChatSubagentStatus.INTERRUPTED
                            or record.parent_session_id not in busy_session_ids
                        )
                    )
                )
            ):
                continue
            try:
                delivered = await self._repair_settled_after_restart(
                    record,
                    deliver=record.parent_session_id not in delivered_pending_parents,
                )
                # One successful delivery pass handles every pending message
                # for the parent. Keep trying another terminal child only if
                # this one was restored without reaching delivery or failed.
                if delivered is not False:
                    delivered_pending_parents.add(record.parent_session_id)
                    self._restart_repaired[record.id] = (
                        await self.get(record.id)
                    ).revision
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.restart_repair_failed",
                    "A finished subagent could not be reconciled after Core restarted.",
                    exc,
                    stage="startup-recovery",
                )

        async for record in self.store.iter_readable_entities(
            ChatSubagent, {"status": ChatSubagentStatus.RUNNING.value}
        ):
            try:
                await self._reconcile_running_after_restart(
                    record, preserve_graceful=preserve_graceful
                )
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.subagent.restart_reconcile_failed",
                    "A running subagent could not be reconciled after Core restarted.",
                    exc,
                    stage="startup-recovery",
                )

    async def _restart_repair_hints(self) -> tuple[set[str], set[str]]:
        """Turns that may own a restart recovery, and conversations still busy.

        Read from the indexed chat-turn projections only, never a turn's
        payload. Both are supersets: a turn whose projection is unknown is
        counted in.
        """

        from sqlalchemy import and_, or_, select

        from .database import EntityRow

        interrupted = EntityRow.chat_turn_status == ChatTurnStatus.INTERRUPTED.value
        recovering = and_(
            interrupted, EntityRow.chat_turn_recovery_visible.is_not(False)
        )
        unfinished = [
            status.value
            for status in ChatTurnStatus
            if status not in _TERMINAL_TURN_STATUS
        ]
        async with self.store.database.session() as session:
            recovering_turn_ids = set(
                await session.scalars(
                    select(EntityRow.id).where(
                        EntityRow.kind == ChatTurn.entity_kind,
                        or_(recovering, EntityRow.chat_turn_status.is_(None)),
                    )
                )
            )
            busy_session_ids = set(
                await session.scalars(
                    select(EntityRow.chat_session_id)
                    .where(
                        EntityRow.kind == ChatTurn.entity_kind,
                        or_(
                            EntityRow.chat_turn_status.in_(unfinished),
                            recovering,
                            EntityRow.chat_turn_status.is_(None),
                        ),
                    )
                    .distinct()
                )
            )
        return recovering_turn_ids, busy_session_ids

    async def _repair_settled_after_restart(
        self, record: ChatSubagent, *, deliver: bool = True
    ) -> bool:
        """Re-run one finished child's settlement, delivery and goal charge.

        ``deliver`` is False when this pass already delivered to the parent:
        delivery depends only on the parent, so once is enough.
        """

        turn = await self._child_turn(record)
        if (
            record.status == ChatSubagentStatus.INTERRUPTED
            and turn is not None
            and restart_recovery_pending(turn)
        ):
            try:
                (await self._restore_restart_record(record, turn))
            except (
                ConflictError
            ):  # diagnostic-expected: recovery rereads a concurrent old-worker write
                pass
            return False
        try:
            if turn is not None and turn.id == record.pending_goal_charge_turn_id:
                (await self._charge_parent_goal(record, turn))
        finally:
            # A failed debit stays pending for a later pass; the report goes
            # out now.
            if deliver:
                await self._deliver(record)
            await self._propagate_descendant_report(record)
        return True

    async def _reconcile_running_after_restart(
        self, record: ChatSubagent, *, preserve_graceful: bool
    ) -> None:
        """Settle one child the previous Core left running, or leave it to its recovery."""

        turn = await self._child_turn(record)
        if (
            preserve_graceful
            and turn is not None
            and turn.backend == ChatBackend.HARNESS
        ):
            # The harness runtime starts after this pass. It settles the turn
            # and reads what it used from the ledger; the pass after it
            # records both here.
            return
        restoring = getattr(self.chat, "restoring_handoff", False)
        if restoring and turn is not None:
            if turn.status in {
                ChatTurnStatus.WAITING_APPROVAL,
                ChatTurnStatus.WAITING_CALLBACK,
            }:
                return
        if turn is not None and (restoring or turn.status == ChatTurnStatus.QUEUED):
            # An admitted turn that never began is restored as it is.
            from .database import ProviderTurnQueueRow

            async with self.store.database.session() as session:
                queued = await session.get(ProviderTurnQueueRow, turn.id)
                if queued is not None and queued.state == "queued":
                    return
        if turn is not None and turn.status == ChatTurnStatus.WAITING_APPROVAL:
            return
        if turn is not None and turn.status == ChatTurnStatus.WAITING_CALLBACK:
            # A question outlives the restart; its parent may not have.
            await self._child_paused(record, turn)
            return
        if turn is not None and self.chat.has_active_provider_turn(turn.id):
            # The startup recovery pass already reclaimed this child.
            return
        if preserve_graceful and turn is not None and safely_stopped_by_core(turn):
            # Keep the parent wait and the child record intact until the
            # post-startup recovery pass has had a chance to reclaim it.
            return
        if (
            turn is not None
            and turn.status in _TERMINAL_TURN_STATUS
            and turn.status != ChatTurnStatus.INTERRUPTED
        ):
            await self._child_settled(record, turn)
            return
        if (
            turn is not None
            and turn.status == ChatTurnStatus.INTERRUPTED
            and turn.request_snapshot.get("recovery", {}).get("required") is True
        ):
            # The child remains a live round. Its own interrupted-response
            # card owns recovery; reporting a terminal interruption to the
            # parent here would contradict that resumable turn.
            self._notify()
            return
        (
            await self._close_child_messages(
                record, "The subagent was interrupted before reading it."
            )
        )
        charge = (
            turn is not None
            and turn.usage.total_tokens > 0
            and await self._ancestor_goal_id(record) is not None
        )
        record = await self.store.update(
            ChatSubagent,
            record.id,
            {
                "status": ChatSubagentStatus.INTERRUPTED,
                "finished_at": utc_now(),
                "usage": _add_usage(record.usage, turn.usage)
                if turn is not None
                else record.usage,
                # The turn names what stopped: Core, or only the project's
                # runtime while Core kept running.
                "error": _bounded(
                    (turn.error if turn is not None else None)
                    or "The process running this subagent stopped before it finished.",
                    1_000,
                ),
                "pending_goal_charge_turn_id": turn.id if charge and turn else None,
            },
            expected_revision=record.revision,
        )
        self._notify()
        if charge and turn is not None:
            await self._settle_goal_charge(record, turn)
        # A parent parked in wait_subagents survives the restart, so deliver
        # the interruption the same way a settled child is: resume a waiting
        # parent, or post the report once the parent is idle.
        await self._deliver((await self.get(record.id)))


_CAPABILITY_CATEGORIES = (
    "tool_names",
    "mcp_servers",
    "skills",
    "command_tools",
    "hooks",
)


def _capability_cursor(category: str, offset: int, digest: str) -> str:
    encoded = json.dumps(
        {"c": category, "o": offset, "d": digest}, separators=(",", ":")
    ).encode()
    return base64.urlsafe_b64encode(encoded).decode().rstrip("=")


def _capability_offset(cursor: str, category: str, digest: str) -> int:
    try:
        if len(cursor) > 4096:
            raise ValueError
        decoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(decoded)
        offset = payload["o"]
        if (
            payload["c"] != category
            or payload["d"] != digest
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
        ):
            raise ValueError
        return offset
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise InvalidToolArguments(
            "capability cursor is invalid or the catalog changed; restart this category"
        ) from exc


def _page_capabilities(
    catalog: dict[str, Any],
    *,
    category: str | None,
    cursor: str | None,
    limit: int,
) -> dict[str, Any]:
    if category is not None and category not in _CAPABILITY_CATEGORIES:
        raise InvalidToolArguments("unknown capability category")
    if cursor is not None and category is None:
        raise InvalidToolArguments("category is required with a capability cursor")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise InvalidToolArguments("capability page limit must be 1-100")
    items = {
        "tool_names": catalog["tool_names"],
        "mcp_servers": sorted(catalog["mcp_servers"], key=lambda item: item["id"]),
        "skills": sorted(catalog["skills"], key=lambda item: item["path"]),
        "command_tools": catalog["command_runtime"]["tool_names"],
        "hooks": sorted(catalog["hooks"], key=lambda item: item["id"]),
    }
    digests = {
        name: hashlib.sha256(
            json.dumps(values, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]
        for name, values in items.items()
    }
    if category is not None:
        values = items[category]
        offset = (
            _capability_offset(cursor, category, digests[category])
            if cursor is not None
            else 0
        )
        if offset >= len(values) and cursor is not None:
            raise InvalidToolArguments("capability cursor is past the end of its list")
        page = list(values[offset : offset + limit])

        def response() -> dict[str, Any]:
            end = offset + len(page)
            return {
                "category": category,
                "total": len(values),
                "items": page,
                "continuation_cursor": (
                    _capability_cursor(category, end, digests[category])
                    if end < len(values)
                    else None
                ),
            }

        while len(page) > 1 and model_result_bytes(response()) > MAX_EXCERPT_BYTES:
            page.pop()
        return response()

    preview = {name: min(10, len(values)) for name, values in items.items()}

    def summary() -> dict[str, Any]:
        result = {
            key: value
            for key, value in catalog.items()
            if key
            not in {"tool_names", "mcp_servers", "skills", "hooks", "command_runtime"}
        }
        result.update(
            {
                "tool_names": items["tool_names"][: preview["tool_names"]],
                "mcp_servers": items["mcp_servers"][: preview["mcp_servers"]],
                "skills": items["skills"][: preview["skills"]],
                "hooks": items["hooks"][: preview["hooks"]],
                "command_runtime": {
                    **catalog["command_runtime"],
                    "tool_names": items["command_tools"][: preview["command_tools"]],
                },
                "counts": {name: len(values) for name, values in items.items()},
                "continuations": {
                    name: _capability_cursor(name, preview[name], digests[name])
                    for name, values in items.items()
                    if preview[name] < len(values)
                },
            }
        )
        return result

    result = summary()
    while model_result_bytes(result) > MAX_EXCERPT_BYTES and any(preview.values()):
        largest = max(preview, key=lambda name: preview[name])
        preview[largest] -= 1
        result = summary()
    return result


def _refuse_when_closed(turn: ChatTurn) -> None:
    if turn.request_snapshot.get(SUBAGENTS_CLOSED_KEY) is True:
        raise GuidedToolError(
            "a Mission's final turn starts no subagent work",
            code="subagents.final_turn",
            category="unavailable_tool",
            problem="This is the Mission's final turn: a subagent started now "
            "could not report before the Mission ends.",
            next_action="Give the final Mission result with the reports you have "
            "and name what is still open. Do not start more work.",
            before_execution=True,
        )


class SupervisorSubagentGoalFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str = Field(min_length=1, max_length=4_000)
    completion_criteria: list[str] = Field(min_length=1, max_length=20)


class SupervisorSubagentStart(BaseModel):
    """A subagent the operator or Butler gives a main agent."""

    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1, max_length=20_000)
    goal: SupervisorSubagentGoalFields
    name: str | None = Field(default=None, max_length=120)
    context: str | None = Field(default=None, max_length=40_000)
    # What the child may use, as in start_subagent. Omitted fields are
    # inherited from the main agent; Core refuses anything it does not have.
    capabilities: dict[str, Any] | None = None
    reasoning_effort: str | None = Field(default=None, max_length=20)
    tier: str | None = Field(default=None, max_length=20)
    request_id: str = Field(min_length=8, max_length=120)


class SupervisorSubagentGoal(BaseModel):
    """A change to one subagent's goal; omitted fields keep their value."""

    model_config = ConfigDict(extra="forbid")

    objective: str | None = Field(default=None, min_length=1, max_length=4_000)
    completion_criteria: list[str] | None = Field(
        default=None, min_length=1, max_length=20
    )
    # The goal's revision; 0 when the subagent has no goal yet.
    expected_goal_revision: int = Field(ge=0)


class SubagentBroker:
    def __init__(self, service: SubagentService):
        self.service = service

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Any | None = None,
    ) -> ToolExecutionResult:
        del scope, approval
        arguments = invocation.arguments
        session_id = invocation.chat_session_id
        if not session_id:
            raise ToolNotPermitted(
                "subagents require a provider chat session", rule="subagents.chat_turn"
            )
        name = invocation.tool_name
        if name == "message_parent":
            message = await self.service.send_to_parent(
                invocation,
                str(arguments.get("message") or ""),
                wait_for_reply=arguments.get("wait_for_reply") is True,
            )
            if not message.expects_reply:
                return ToolExecutionResult(
                    output={
                        "message_id": message.id,
                        "note": "Sent. The delegating assistant receives it before "
                        "its next step, or when it next works.",
                    }
                )
            wait = {"reply_to": message.id}
            if await self.service.wait_ready(wait):
                output, _ = await self.service.wait_result(wait)
                return ToolExecutionResult(output=output)
            raise SubagentWaitPending(
                wait, "Waiting for the delegating assistant to reply."
            )
        if name == SUBAGENT_GOAL_TOOL_NAME:
            return ToolExecutionResult(
                output=(await self.service.report_goal_outcome(invocation))
            )
        if name == "read_parent_messages":
            return ToolExecutionResult(
                output=(await self.service.read_parent_messages(invocation))
            )
        if name == "start_subagent":
            record = await self.service.start(
                invocation,
                task=str(arguments.get("task") or ""),
                name=arguments.get("name")
                if isinstance(arguments.get("name"), str)
                else None,
                context=arguments.get("context")
                if isinstance(arguments.get("context"), str)
                else None,
                reasoning_effort=arguments.get("reasoning_effort")
                if isinstance(arguments.get("reasoning_effort"), str)
                else None,
                capabilities=arguments.get("capabilities"),
                tier=arguments.get("tier")
                if isinstance(arguments.get("tier"), str)
                else None,
                goal=arguments.get("goal"),
            )
            return ToolExecutionResult(
                output=self.service.start_output(record, harness=False)
            )
        if name == "list_subagent_capabilities":
            if not invocation.chat_turn_id:
                raise refused_before_execution(
                    InvalidToolArguments("a parent turn is required")
                )
            return ToolExecutionResult(
                output=await self.service.available_capabilities(
                    invocation.chat_turn_id,
                    category=arguments.get("category"),
                    cursor=arguments.get("cursor"),
                    limit=arguments.get("limit", 25),
                )
            )
        if name == "list_subagents":
            return ToolExecutionResult(
                output=(await self.service.list_output(session_id))
            )
        if name == "message_subagent":
            return ToolExecutionResult(
                output=await self.service.send_to_child(
                    session_id,
                    str(arguments.get("subagent_id") or ""),
                    str(arguments.get("message") or ""),
                    parent_turn_id=invocation.chat_turn_id,
                    idempotency_key=invocation.idempotency_key,
                )
            )
        if name == "stop_subagent":
            record = await self.service._owned(
                session_id, str(arguments.get("subagent_id") or "")
            )
            record = await self.service.stop(record.id)
            return ToolExecutionResult(
                output={"subagent_id": record.id, "status": record.status.value}
            )
        if name == "wait_subagents":
            mode = "any" if arguments.get("mode") == "any" else "all"
            raw_ids = arguments.get("subagent_ids")
            ids = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else None
            records = await self.service.resolve_wait(session_id, ids)
            if not records:
                raise refused_before_execution(
                    InvalidToolArguments("there are no subagents to wait for")
                )
            resolved = [item.id for item in records]
            if await self.service.wait_satisfied(resolved, mode):
                return ToolExecutionResult(
                    output=(await self.service.wait_output(resolved))
                )
            if await follow_up_queued(self.service.store, session_id):
                # Parking now would hold the queued follow-up for as long as
                # the subagents run; report their current state instead.
                output = await self.service.wait_output(resolved)
                output["follow_up_waiting"] = FOLLOW_UP_WAITING_NOTE
                return ToolExecutionResult(output=output)
            raise SubagentWaitPending(
                {"ids": resolved, "mode": mode},
                "Waiting for delegated work.",
            )
        raise refused_before_execution(
            InvalidToolArguments(f"unsupported subagent capability {name!r}")
        )


def _spec(
    name: str,
    description: str,
    properties: dict[str, Any],
    *,
    optional: frozenset[str] = frozenset(),
) -> ToolSpec:
    return ToolSpec(
        name=name,
        display_name="Collect delegated reports" if name == "wait_subagents" else None,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": sorted(set(properties) - optional),
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
        budget_class="artifact_query",
    )


def subagent_specs() -> dict[str, ToolSpec]:
    specs = [
        _spec(
            "list_subagent_capabilities",
            "Summarize assignable tools, MCP servers, skills, hooks, and runtime status. For long lists, select a category and pass the returned continuation_cursor as cursor to enumerate every item.",
            {
                "category": {
                    "type": "string",
                    "enum": [
                        "tool_names",
                        "mcp_servers",
                        "skills",
                        "command_tools",
                        "hooks",
                    ],
                },
                "cursor": {
                    "type": "string",
                    "maxLength": 4096,
                    "description": "A continuation_cursor returned by this tool.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            optional=frozenset({"category", "cursor", "limit"}),
        ),
        _spec(
            "start_subagent",
            "Delegate one independent multi-step task to a parallel subagent with "
            "the same tools. Returns immediately with its id. Choose tier for "
            "the task (bulk or deep; Core picks the model) and pass "
            "reasoning_effort, or omit it for low where the model offers it. "
            "An operator effort setting overrides this choice.",
            {
                "task": {
                    "type": "string",
                    "description": "Complete, self-contained instructions and the expected report.",
                },
                "name": {
                    "type": ["string", "null"],
                    "description": "Short label shown to the operator, e.g. 'Map API routes'.",
                },
                "context": {
                    "type": ["string", "null"],
                    "description": "Facts from this conversation the subagent needs.",
                },
                "reasoning_effort": {
                    "type": ["string", "null"],
                    "enum": [*REASONING_EFFORTS, None],
                    "description": SUBAGENT_EFFORT_DESCRIPTION,
                },
                "tier": {
                    "type": ["string", "null"],
                    "enum": [*SUBAGENT_TIERS, None],
                    "description": SUBAGENT_TIER_DESCRIPTION,
                },
                "goal": subagent_goal_schema(nullable=True),
                "capabilities": subagent_capabilities_schema(),
            },
            optional=frozenset({"capabilities", "goal", "tier"}),
        ),
        _spec(
            "wait_subagents",
            "Pause until subagents finish and return their reports. Omit ids to wait "
            "for every running subagent. Returns early when one of them sends you a "
            "message or waits on a question.",
            {
                "subagent_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "mode": {
                    "type": ["string", "null"],
                    "enum": ["all", "any", None],
                    "description": "all (default) waits for every listed subagent; any returns on the first.",
                },
            },
        ),
        _spec(
            "list_subagents",
            "List this conversation's subagents with their status, their messages "
            "to you and any report you have not received.",
            {},
        ),
        _spec(
            "message_subagent",
            "Send one of your subagents a message: new instructions, a correction "
            "or the answer to its question. A running subagent reads it before its "
            "next step; a finished one starts another round with it.",
            {
                "subagent_id": {"type": "string"},
                "message": {
                    "type": "string",
                    "description": "What it should know or do. It cannot see this conversation.",
                },
            },
        ),
        _spec(
            "stop_subagent",
            "Stop a running subagent.",
            {"subagent_id": {"type": "string"}},
        ),
    ]
    return {spec.name: spec for spec in specs}


def subagent_child_specs(*, goal: bool = False) -> dict[str, ToolSpec]:
    specs = [
        _spec(
            "message_parent",
            "Send a message to the assistant that delegated your task: a finding it "
            "must act on before your report, or a question only it can answer. With "
            "wait_for_reply your work pauses until it answers or can no longer.",
            {
                "message": {
                    "type": "string",
                    "description": "Self-contained: it sees only this message.",
                },
                "wait_for_reply": {
                    "type": ["boolean", "null"],
                    "description": "Pause until the delegating assistant replies. Default false.",
                },
            },
        ),
        _spec(
            "read_parent_messages",
            "Return messages from the assistant that delegated your task that you "
            "have not read. New ones are also delivered before your next step.",
            {},
        ),
    ]
    if goal:
        specs.append(
            _spec(
                SUBAGENT_GOAL_TOOL_NAME,
                "Declare the outcome of your goal, just before your final report. "
                "met: every completion criterion holds, with one evidence item for "
                "each, in order. blocked: something you cannot resolve stops you; "
                "say what is needed. Core starts you again if you finish without it.",
                {
                    "outcome": {"type": "string", "enum": ["met", "blocked"]},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 4_000},
                    "evidence": {
                        "type": ["array", "null"],
                        "maxItems": 20,
                        "items": {"type": "string", "minLength": 1, "maxLength": 1_000},
                        "description": "For met: what shows each criterion holds.",
                    },
                },
                optional=frozenset({"evidence"}),
            )
        )
    return {spec.name: spec for spec in specs}


def subagent_components(
    service: SubagentService,
    *,
    engagement_id: str,
    workspace: Path,
    scope: ScopePolicy | None = None,
    closed: bool = False,
) -> RuntimeToolComponents:
    specs = subagent_specs()
    if closed:
        # A message to a finished subagent starts it again.
        for name in ("start_subagent", "message_subagent"):
            del specs[name]
    return RuntimeToolComponents(
        broker=SubagentBroker(service),
        scope=require_project_scope(scope, "Subagent"),
        workspace=workspace,
        specs=specs,
        # The versioned contract, not a hash of the specs: Nebula's own tools
        # change with Core, and a parked parent must resume across that.
        runtime_digest=SUBAGENT_TOOLS_CONTRACT,
    )


def contract_digest_segment(segment: str) -> str:
    """One ``+``-joined segment of a recorded runtime digest, with the
    subagent tools' pre-version fingerprint read as contract version 1."""

    if _LEGACY_SUBAGENT_DIGEST.fullmatch(segment):
        return SUBAGENT_TOOLS_CONTRACT
    return segment


def subagent_child_components(
    service: SubagentService,
    *,
    engagement_id: str,
    workspace: Path,
    scope: ScopePolicy | None = None,
    goal: bool = False,
) -> RuntimeToolComponents:
    """The tools every subagent turn gets to talk to its parent.

    No runtime digest: they are Nebula's own and add nothing a paused turn
    must match on resume.
    """

    return RuntimeToolComponents(
        broker=SubagentBroker(service),
        scope=require_project_scope(scope, "Subagent reply"),
        workspace=workspace,
        specs=subagent_child_specs(goal=goal),
        runtime_digest="",
    )


__all__ = [
    "CoreDelivery",
    "DeliveryItem",
    "GOAL_BUDGET_STOP_NOTE",
    "HARNESS_RESULT_BYTES",
    "HARNESS_WAIT_DEFAULT_SECONDS",
    "HARNESS_WAIT_MAX_SECONDS",
    "PARENT_STOPPED_NOTE",
    "REQUESTED_STOP_NOTE",
    "PROVIDER_RESULT_BYTES",
    "SUBAGENT_TOOLS_CONTRACT",
    "SUBAGENT_CHILD_INSTRUCTIONS",
    "SUBAGENT_CHILD_TOOL_NAMES",
    "SUBAGENT_GOAL_KEY",
    "SUBAGENT_GOAL_TOOL_NAME",
    "SUBAGENT_GOALS_OFFERED_KEY",
    "FOLLOW_UP_WAITING_NOTE",
    "SUBAGENT_EFFORT_DESCRIPTION",
    "SUBAGENT_LIMIT_CEILING",
    "SUBAGENT_ROUTING_INSTRUCTIONS",
    "BULK_CHECK_IN_EVENT",
    "BULK_CHECK_IN_KEY",
    "SUBAGENT_TIERS",
    "SUBAGENT_TIER_DESCRIPTION",
    "SUBAGENT_TOOL_NAMES",
    "SUBAGENTS_CLOSED_KEY",
    "ParentUpdate",
    "SubagentBroker",
    "SubagentNotStarted",
    "SubagentRoundSuperseded",
    "SubagentService",
    "SubagentWaitPending",
    "contract_digest_segment",
    "harness_result_fits",
    "harness_subagent_instructions",
    "is_subagent_session",
    "pack_delivery",
    "provider_result_fits",
    "subagent_child_components",
    "subagent_goal_state",
    "subagent_child_specs",
    "subagent_components",
    "subagent_limit",
    "subagent_routing_instructions",
    "subagent_specs",
    "update_text",
]
