"""Project-bound chat and mission operations for Butler.

This is a project-bound control plane over Core's chat and mission services.
"""

from __future__ import annotations

from .runtime_holds import routable
from .work_priority import marked_high
from .async_utils import resolve_workspace

import asyncio
import os
from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import FastAPI
from jsonschema import Draft202012Validator, ValidationError
from sqlalchemy import or_, select

from .chat import (
    ChatCompletionRequest,
    ChatRequestMessage,
    ChatRuntimeSwitchPreflightRequest,
    ChatService,
)
from .chat_assistant_config import (
    ChatAssistantConfigPatch,
    chat_assistant_config,
    chat_request_settings,
    update_chat_assistant_config,
)
from .chat_goal_addenda import PRUNED_NOTES_KEY
from .chat_goals import (
    ChatGoalService,
    GoalConversationCreate,
    GoalCreate,
    GoalHandoffRequest,
    GoalNoteCreate,
    GoalUpdate,
    GoalWrite,
)
from .chat_queue import ChatQueueService, QueueWrite
from .chat_schedules import ChatScheduleService, ScheduleCreate, ScheduleWrite
from .chat_subagents import (
    SUBAGENT_TIERS,
    is_subagent_session,
    subagent_capabilities_schema,
    subagent_goal_schema,
)
from .browser_automation import (
    BrowserAutonomyRequestModel,
    LEASE_MAX_DURATION_SECONDS,
)
from .butler_timeline import ButlerTimeline
from .domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    AssistantDefaults,
    BrowserIdentity,
    ButlerAuthorityPolicy,
    BrowserSession,
    BrowserSessionStatus,
    ChatBackend,
    ChatGoal,
    ChatMessage,
    ChatPlanDirective,
    ChatTaskPlan,
    ChatRole,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    Engagement,
    GoalModelRuntime,
    HarnessProfile,
    HarnessKind,
    HarnessSession,
    HarnessInteraction,
    HarnessInteractionStatus,
    HarnessTurnOrigin,
    HarnessTurnStatus,
    HarnessTurn,
    McpServerProfile,
    OperationEvent,
    ProviderProfile,
    RunBackend,
    RunEvent,
    RunStatus,
    ScopePolicy,
    Task,
    ToolCallOrigin,
    message_is_replaced,
)
from .harnesses import (
    HarnessConfigurationError,
    HarnessRuntimeService,
    _session_native_capabilities,
)
from .mcp import usable_mcp_tools
from .native_hooks import discover_native_hooks
from .providers import REASONING_EFFORTS
from .settings_assistant_tools import model_choices
from .database import EntityRow
from .storage import NebulaStore, NotFoundError, readable_entities
from .work import (
    WORK_ACTOR_HEADER,
    WORK_DEDUPE_KEY_DESCRIPTION,
    WORK_ITEM_SCHEMA_PROPERTIES,
    WORK_OUTCOME_PROPERTIES,
    WORK_REOPEN_PROPERTY,
    WORK_SCHEMA_RULES,
    ButlerStageSummariesWrite,
    WorkCheckIn,
    WorkCreate,
    WorkPatch,
    WorkService,
    WorkSettingPatch,
    WorkStagesPatch,
    is_needs_you_title,
    refuse_agent_needs_you,
)


EMPTY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {},
}
HARNESS_QUOTA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "profile_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "Harness profile ID from runtimes.harnesses[].id; an exact profile name also works when it is unique.",
        },
        "refresh": {"type": "boolean"},
    },
    "required": ["profile_id"],
}
TIMELINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "agent": {"type": "string", "minLength": 1, "maxLength": 200},
        "hours": {"type": "integer", "minimum": 1, "maximum": 720},
        "limit": {"type": "integer", "minimum": 1, "maximum": 80},
        "cursor": {"type": "string", "minLength": 1, "maxLength": 2000},
    },
    "anyOf": [
        {"required": ["session_id"]},
        {"required": ["agent"]},
        {"required": ["cursor"]},
    ],
}
CATALOG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"operation": {"type": "string"}},
}
CHAT_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"session_id": {"type": "string", "minLength": 1, "maxLength": 200}},
    "required": ["session_id"],
}
CHAT_SETTINGS_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"session_id": {"type": "string", "minLength": 1, "maxLength": 200}},
    "required": ["session_id"],
}
CHAT_SETTINGS_FIELDS: dict[str, Any] = {
    "backend": {"type": "string", "enum": ["provider", "harness"]},
    "profile_id": {"type": "string", "minLength": 1, "maxLength": 200},
    "model": {"type": "string", "minLength": 1, "maxLength": 500},
    "reasoning_effort": {
        "type": ["string", "null"],
        "enum": [None, "none", "minimal", "low", "medium", "high", "xhigh"],
        "description": (
            "Provider reasoning effort for this chat's task. Unset runs at low "
            "where the model offers it. Choose high for complex, ambiguous or "
            "multi-step work such as vulnerability reasoning, root-causing, or "
            "design; keep low for routine lookups, command runs, file reads and "
            "summaries. An effort you set is kept by Goal models routing; null "
            "returns the chat to the default."
        ),
    },
    "harness_reasoning_effort": {"type": ["string", "null"]},
    "harness_service_tier": {"type": ["string", "null"]},
    "harness_mode": {"type": ["string", "null"]},
    "harness_cyber_access_program": {
        "type": ["string", "null"],
        "enum": [None, "automatic", "standard", "daybreakBlue", "daybreakRed"],
    },
    "mcp_server_ids": {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": 64,
        "description": "Select enabled MCP servers by ID from chat_settings.available.mcp_servers. Their tools are attached on the next message; in a Claude chat, a server whose tool definitions are too large to send every time is offered through tool_catalog instead. Preserve existing IDs when adding a server.",
    },
    "excluded_mcp_server_ids": {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": 64,
        "description": "Provider conversations: exclude every tool from these servers next turn, including directory, discovery and ranking. Read saved settings first. Rechecking mcp_server_ids clears that exclusion; untouched servers remain on demand.",
    },
    "mcp_context_mode": {
        "type": "string",
        "enum": ["on_demand", "always_loaded"],
        "description": "Provider next-turn MCP tool context. on_demand sends a brief directory and loads full schemas only on tool_catalog.load in this turn; the next new turn drops loaded schemas. always_loaded explicitly sends selected servers' full schemas. Chats without a saved value use on_demand. Read fresh settings; never change an active turn's snapshot. Project-pinned tools remain loaded and excluded servers remain absent.",
    },
    "hook_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
    "include_knowledge": {"type": "boolean"},
    "allow_cloud_knowledge": {"type": "boolean"},
    "tools_enabled": {
        "type": "boolean",
        "description": "Enable built-in chat tools. This does not select MCP servers; browser-security-testing-tools must be selected with mcp_server_ids when available.",
    },
    "planning_enabled": {
        "type": "boolean",
        "description": "Ask the agent to share a task plan and pass it to subagents. Normal tool use remains available. The saved next-turn switch defaults off.",
    },
    "allow_subagents": {"type": "boolean"},
    "allow_agent_messaging": {"type": "boolean"},
    "max_active_subagents": {"type": ["integer", "null"], "minimum": 1, "maximum": 100},
    "subagent_provider_id": {"type": ["string", "null"]},
    "subagent_harness_profile_id": {"type": ["string", "null"]},
    "subagent_model": {"type": ["string", "null"]},
    "subagent_reasoning_effort": {
        "type": ["string", "null"],
        "enum": [None, "none", "minimal", "low", "medium", "high", "xhigh"],
    },
}
SET_CHAT_SETTINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "session_id": CHAT_SETTINGS_TARGET_SCHEMA["properties"]["session_id"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "settings": {
            "type": "object",
            "additionalProperties": False,
            "properties": CHAT_SETTINGS_FIELDS,
            "minProperties": 1,
        },
    },
    "required": ["session_id", "expected_revision", "settings"],
}
ASSISTANT_DEFAULTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {},
}


def _inline_schema_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema['properties']`` with every local ``$ref`` replaced by its body.

    Tool schemas travel without the model's ``$defs``, so a nested setting
    such as ``harness_failover`` must carry its definition inline.
    """

    definitions = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return resolve(definitions[ref.removeprefix("#/$defs/")])
            return {key: resolve(value) for key, value in node.items()}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return resolve(schema["properties"])


SET_ASSISTANT_DEFAULTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "expected_revision": {"type": "integer", "minimum": 1},
        "settings": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **_inline_schema_refs(
                    AssistantDefaults.model_json_schema(by_alias=False)
                ),
                "backend": {
                    "type": ["string", "null"],
                    "enum": [None, "provider", "harness"],
                },
            },
            "minProperties": 1,
        },
    },
    "required": ["expected_revision", "settings"],
}
REQUIRE_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "target_kind": {"type": "string", "enum": ["agent", "goal", "turn"]},
        "target_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "expected_revision": {"type": "integer", "minimum": 1},
        "reason": {"type": "string", "minLength": 20, "maxLength": 2000},
    },
    "required": [
        "session_id",
        "target_kind",
        "target_id",
        "expected_revision",
        "reason",
    ],
}
MISSION_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"run_id": {"type": "string", "minLength": 1, "maxLength": 200}},
    "required": ["run_id"],
}
START_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "prompt": {"type": "string", "minLength": 1, "maxLength": 20000},
        "backend": {"type": "string", "enum": ["provider", "harness"]},
        "profile_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "model": {"type": "string", "minLength": 1, "maxLength": 500},
        "tools_enabled": {"type": "boolean"},
        "harness_session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "settings": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                key: value
                for key, value in CHAT_SETTINGS_FIELDS.items()
                if key not in {"backend", "profile_id", "model"}
            },
            "minProperties": 1,
        },
    },
    "required": ["prompt"],
}
MESSAGE_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "text": {"type": "string", "minLength": 1, "maxLength": 20000},
        "delivery": {"type": "string", "enum": ["next", "steer", "immediate"]},
    },
    "required": ["session_id", "text"],
}
AWAIT_CHAT_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "item_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "turn_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "timeout_seconds": {"type": "integer", "minimum": 0, "maximum": 25},
    },
    "required": ["session_id"],
    "oneOf": [{"required": ["item_id"]}, {"required": ["turn_id"]}],
}
START_MISSION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "minLength": 1, "maxLength": 300},
        "objective": {"type": "string", "minLength": 1, "maxLength": 10000},
        "backend": {"type": "string", "enum": ["provider", "harness"]},
        "profile_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "model": {"type": "string", "minLength": 1, "maxLength": 500},
        "max_tool_calls": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100,
            "description": "Total mission tool-call budget. With browser_autonomy, this budgets browser tools and does not request the Kali command runtime; browser_autonomy.max_commands separately limits the lease.",
        },
        "browser_autonomy": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "targets": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 256,
                    "items": {"type": "string", "minLength": 1, "maxLength": 2048},
                    "uniqueItems": True,
                },
                "allowed_risk_classes": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1,
                    "uniqueItems": True,
                    "description": "Delegated browser work is limited to passive inspection. Active testing stays in the operator-controlled Browser.",
                    "items": {
                        "type": "string",
                        "enum": ["passive"],
                    },
                },
                "credential_refs": {
                    "type": "array",
                    "maxItems": 0,
                    "uniqueItems": True,
                    "description": "Credential grants remain in the operator-controlled Browser; leave this empty.",
                    "items": {"type": "string", "minLength": 1, "maxLength": 200},
                },
                "duration_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": LEASE_MAX_DURATION_SECONDS,
                },
                "max_commands": {"type": "integer", "minimum": 1, "maximum": 100},
                "max_requests": {"type": "integer", "minimum": 1, "maximum": 1000000},
                "max_body_bytes": {"type": "integer", "minimum": 0, "maximum": 8388608},
            },
            "required": [
                "session_id",
                "targets",
                "allowed_risk_classes",
                "duration_seconds",
                "max_commands",
                "max_requests",
                "max_body_bytes",
            ],
        },
    },
    "required": ["name", "objective"],
}
STEER_MISSION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **MISSION_TARGET_SCHEMA["properties"],
        "text": {"type": "string", "minLength": 1, "maxLength": 20000},
    },
    "required": ["run_id", "text"],
}
ACTION_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"action_id": {"type": "string", "minLength": 1, "maxLength": 200}},
    "required": ["action_id"],
}
DECIDE_APPROVAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **ACTION_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "decision": {"type": "string", "enum": ["approve", "reject", "stop"]},
        "reason": {"type": "string", "maxLength": 1000},
    },
    "required": ["action_id", "expected_revision", "decision"],
}
RESOLVE_DELIVERY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **ACTION_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "resolution": {"type": "string", "enum": ["delivered", "discarded"]},
        "reason": {"type": "string", "maxLength": 1000},
    },
    "required": ["action_id", "expected_revision", "resolution"],
}
ANSWER_QUESTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **ACTION_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "action": {"type": "string", "enum": ["answer", "decline", "cancel"]},
        "response": {"type": "object", "maxProperties": 32},
    },
    "required": ["action_id", "expected_revision", "action"],
}
SET_PRIORITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "priority": {"type": "string", "enum": ["high", "normal"]},
    },
    "required": ["priority"],
}
UPDATE_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
        "archived": {"type": "boolean"},
        "pinned": {"type": "boolean"},
        "flag_color": {
            "type": ["string", "null"],
            "enum": [None, "red", "orange", "yellow", "green", "blue", "purple"],
        },
    },
    "required": ["session_id", "expected_revision"],
}
HOLD_CHATS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "session_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 200},
            "maxItems": 200,
        },
        "all_active": {"type": "boolean"},
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
RELEASE_CHATS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "batch_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "session_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 200},
            "maxItems": 200,
        },
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
HOLD_PROJECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
RELEASE_PROJECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
CHAT_MESSAGES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "before_message_id": {"type": "string", "minLength": 1, "maxLength": 200},
    },
    "required": ["session_id"],
}
REWIND_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "before_message_id": {"type": "string", "minLength": 1, "maxLength": 200},
    },
    "required": ["session_id", "expected_revision", "before_message_id"],
}
FORK_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "through_message_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
    },
    "required": ["session_id", "expected_revision", "through_message_id"],
}
DELETE_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "confirm_title": {"type": "string", "minLength": 1, "maxLength": 300},
    },
    "required": ["session_id", "expected_revision", "confirm_title"],
}
RETRY_CHAT_TURN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "turn_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "expected_revision": {"type": "integer", "minimum": 1},
    },
    "required": ["session_id", "turn_id", "expected_revision"],
}
RETRY_MISSION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **MISSION_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "allow_cloud_tool_results": {"type": "boolean"},
    },
    "required": ["run_id", "expected_revision"],
}
PAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"offset": {"type": "integer", "minimum": 0}},
}
CHATS_PAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "offset": {"type": "integer", "minimum": 0},
        "query": {
            "type": "string",
            "maxLength": 512,
            "description": "Title words; a chat matches when its title contains any word, case-insensitive.",
        },
    },
}
WORK_ITEM_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "item_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "description_offset": {"type": "integer", "minimum": 0},
    },
    "required": ["item_id"],
}
WORK_STAGE_KEY_SCHEMA: dict[str, Any] = {
    "type": "string",
    "pattern": "^[a-z0-9][a-z0-9_-]{0,63}$",
    "description": "A stage key from nebula.work.work_stages.",
}
BUTLER_STAGE_SUMMARIES_SCHEMA = ButlerStageSummariesWrite.model_json_schema()
GOAL_DEDUPE_KEY_DESCRIPTION = (
    "A project-wide name for this goal's work, such as the defect's error "
    "signature. While a goal with this key is open in the project, Core returns "
    "it with already_exists=true instead of creating another; join that goal."
)
WORK_ITEM_CREATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
        "description": {"type": "string", "maxLength": 20000},
        "status": {
            "type": "string",
            "enum": ["backlog", "ready", "in_progress", "blocked", "review", "done"],
        },
        "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]},
        "assignee_session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "stage": WORK_STAGE_KEY_SCHEMA,
        **WORK_ITEM_SCHEMA_PROPERTIES,
        **WORK_OUTCOME_PROPERTIES,
        "request_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "dedupe_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": WORK_DEDUPE_KEY_DESCRIPTION,
        },
    },
    "required": ["title", "request_id"],
}
WORK_ITEM_UPDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "item_id": WORK_ITEM_TARGET_SCHEMA["properties"]["item_id"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
        "description": {"type": "string", "maxLength": 20000},
        "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]},
        "assignee_session_id": {"type": ["string", "null"], "maxLength": 200},
        "stage": {
            "type": ["string", "null"],
            "pattern": WORK_STAGE_KEY_SCHEMA["pattern"],
            "description": "A stage key from nebula.work.work_stages; null clears it.",
        },
        "kind": {
            **WORK_ITEM_SCHEMA_PROPERTIES["kind"],
            "type": ["string", "null"],
        },
        "parent_item_id": {
            **WORK_ITEM_SCHEMA_PROPERTIES["parent_item_id"],
            "type": ["string", "null"],
        },
        "outcome": {
            **WORK_OUTCOME_PROPERTIES["outcome"],
            "type": ["string", "null"],
            "description": "An outcome key from nebula.work.work_stages; a final one closes the item at its stage; null reopens it.",
        },
        "outcome_reason": WORK_OUTCOME_PROPERTIES["outcome_reason"],
    },
    "required": ["item_id", "expected_revision"],
}
WORK_ITEM_CHECK_IN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "item_id": WORK_ITEM_TARGET_SCHEMA["properties"]["item_id"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "summary": {"type": "string", "minLength": 1, "maxLength": 4000},
        "next_step": {"type": "string", "maxLength": 2000},
        "blocker": {
            "type": "string",
            "maxLength": 2000,
            "description": "Only when the work cannot continue; any blocker saves the item as blocked whatever status is given.",
        },
        "status": WORK_ITEM_CREATE_SCHEMA["properties"]["status"],
        "stage": WORK_STAGE_KEY_SCHEMA,
        **WORK_OUTCOME_PROPERTIES,
        **WORK_REOPEN_PROPERTY,
        "request_id": {"type": "string", "minLength": 1, "maxLength": 200},
    },
    "required": ["item_id", "expected_revision", "summary", "request_id"],
}
WORK_SETTING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "enabled": {"type": "boolean"},
        "expected_revision": {"type": "integer", "minimum": 1},
    },
    "required": ["enabled", "expected_revision"],
}
WORK_STAGES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "stages": {
            "type": "array",
            "maxItems": 12,
            "description": "The project's full ordered stage list; it replaces the saved list.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "key": WORK_STAGE_KEY_SCHEMA,
                    "label": {"type": "string", "minLength": 1, "maxLength": 60},
                    "flag_when_empty": {"type": "boolean"},
                    "criteria": {
                        "type": "string",
                        "maxLength": 500,
                        "description": "What must be true for an item to enter this stage; agents see it.",
                    },
                },
                "required": ["key", "label"],
            },
        },
        "kinds": {
            "type": "array",
            "maxItems": 12,
            "description": "Optional: the full list of item kinds; omit to keep the saved list.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "key": WORK_STAGE_KEY_SCHEMA,
                    "label": {"type": "string", "minLength": 1, "maxLength": 60},
                    "description": {"type": "string", "maxLength": 500},
                    "parent_kind": WORK_STAGE_KEY_SCHEMA,
                    "first_stage": WORK_STAGE_KEY_SCHEMA,
                    "last_stage": WORK_STAGE_KEY_SCHEMA,
                },
                "required": ["key", "label"],
            },
        },
        "outcomes": {
            "type": "array",
            "maxItems": 16,
            "description": "Optional: the full list of outcomes; omit to keep the saved list.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "key": WORK_STAGE_KEY_SCHEMA,
                    "label": {"type": "string", "minLength": 1, "maxLength": 60},
                    "final": {"type": "boolean"},
                    "tone": {
                        "type": "string",
                        "enum": ["green", "red", "orange", "blue", "muted"],
                    },
                },
                "required": ["key", "label"],
            },
        },
        "expected_revision": {"type": "integer", "minimum": 1},
    },
    "required": ["stages", "expected_revision"],
}
WORK_UPDATES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "item_id": WORK_ITEM_TARGET_SCHEMA["properties"]["item_id"],
        "offset": {"type": "integer", "minimum": 0},
    },
    "required": ["item_id"],
}
WORK_UPDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "item_id": WORK_ITEM_TARGET_SCHEMA["properties"]["item_id"],
        "update_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "field": {"type": "string", "enum": ["summary", "next_step", "blocker"]},
        "content_offset": {"type": "integer", "minimum": 0},
    },
    "required": ["item_id", "update_id"],
}


def _validate_work_item_arguments(
    arguments: dict[str, Any], schema: dict[str, Any]
) -> None:
    """Enforce the catalog schema when a model calls the managed Work gateway."""

    try:
        Draft202012Validator(schema).validate(arguments)
    except ValidationError as exc:
        raise ValueError(f"invalid Work item arguments: {exc.message}") from exc


GOAL_CREATE_FIELDS: dict[str, Any] = {
    "objective": {"type": "string", "minLength": 1, "maxLength": 20000},
    "completion_criteria": {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "minItems": 1,
        "maxItems": 50,
    },
    "plan": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
    "resume_instruction": {
        "type": "string",
        "minLength": 1,
        "maxLength": 4000,
        "description": "Text Core sends as a new user turn when this paused or blocked goal is explicitly resumed. Omit to keep the existing or default instruction; automatic continuations use separate Core text.",
    },
    "token_budget": {"type": ["integer", "null"], "minimum": 1},
    "time_budget_seconds": {"type": ["integer", "null"], "minimum": 1800},
    "step_budget": {"type": ["integer", "null"], "minimum": 1},
    "child_budget": {"type": ["integer", "null"], "minimum": 0, "maximum": 32},
    "completion_requires_review": {
        "type": "boolean",
        "description": "Hold the agent's own goal.complete for closure review: Core stops the goal blocked with its proposed summary and evidence until the operator or Butler approves it (goal_action complete) or sends it back (goal_action resume with reason). Default false.",
    },
}
CREATE_GOAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {**CHAT_TARGET_SCHEMA["properties"], **GOAL_CREATE_FIELDS},
    "required": ["session_id", "objective", "completion_criteria"],
}
# Butler never runs work on Codex except on this model and cyber access:
# other Codex models do not offer Daybreak Blue, and without it Codex's
# cybersecurity filter pauses the work. A goal Butler creates without naming
# a runtime also runs on it. Effort is the goal's own choice: medium unless
# the operator or Butler names another effort the model advertises.
BUTLER_GOAL_MODEL = "gpt-6-sol"
BUTLER_GOAL_EFFORT = "medium"
BUTLER_GOAL_CYBER_ACCESS = "daybreakBlue"
BUTLER_GOAL_ROUTE_TEXT = (
    f"Codex {BUTLER_GOAL_MODEL} with Daybreak Blue "
    f"({BUTLER_GOAL_EFFORT} effort unless harness_reasoning_effort names another)"
)
_RUNTIME_SETTINGS = frozenset(
    {
        "backend",
        "profile_id",
        "model",
        "harness_reasoning_effort",
        "harness_cyber_access_program",
        "subagent_harness_profile_id",
        "subagent_model",
    }
)
# What a pin (Goal models → Pin, or Butler's route release) keeps on a goal chat.
_LOCKED_RUNTIME_SETTINGS = _RUNTIME_SETTINGS | {
    "reasoning_effort",
    "harness_service_tier",
    "subagent_provider_id",
    "subagent_reasoning_effort",
}
START_GOAL_CONVERSATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **GOAL_CREATE_FIELDS,
        "dedupe_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": GOAL_DEDUPE_KEY_DESCRIPTION,
        },
        "backend": {"type": "string", "enum": ["provider", "harness"]},
        "profile_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "model": {
            "type": "string",
            "minLength": 1,
            "maxLength": 500,
            "description": "Omit backend, profile_id and model to run on "
            + BUTLER_GOAL_ROUTE_TEXT
            + ". A Codex harness always runs that route.",
        },
        "tools_enabled": {
            "type": "boolean",
            "description": "Defaults to true: the goal gets the project's command tools and, in Host mode, the harness shell and workspace. Pass false only for a discussion-only goal that must not run commands.",
        },
        "planning_enabled": {"type": "boolean"},
        "mcp_server_ids": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 64,
        },
        "mcp_context_mode": CHAT_SETTINGS_FIELDS["mcp_context_mode"],
        "reasoning_effort": {
            "type": "string",
            "enum": ["none", "minimal", "low", "medium", "high", "xhigh"],
            "description": "Provider-only reasoning effort for this goal's task. Omit for the Goal models default, or low where none is set. Choose high for complex, ambiguous or multi-step work such as vulnerability reasoning, root-causing, or design; keep low for routine lookups, command runs, file reads and summaries. Goal models routing keeps the effort you choose. For a harness, use harness_reasoning_effort instead.",
        },
        "harness_reasoning_effort": {
            "type": "string",
            "minLength": 1,
            "maxLength": 100,
            "description": "Harness-only reasoning effort advertised for the selected model. A Codex goal runs "
            + BUTLER_GOAL_EFFORT
            + " unless this names another effort gpt-6-sol advertises; pass it only when the operator asks for a specific effort.",
        },
        "allow_subagents": {"type": "boolean"},
        "allow_agent_messaging": {"type": "boolean"},
        "max_active_subagents": {"type": "integer", "minimum": 1, "maximum": 100},
        "subagent_reasoning_effort": {"type": "string"},
    },
    "required": ["objective", "completion_criteria"],
}
PROPOSE_GOAL_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **START_GOAL_CONVERSATION_SCHEMA["properties"],
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
        "reports_to_session_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "A listed main chat this goal chat reports to. Omit to report to this Butler conversation.",
        },
    },
    "required": ["title", "objective", "completion_criteria"],
}
UPDATE_GOAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CREATE_GOAL_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "active_plan_index": {
            "type": ["integer", "null"],
            "minimum": 0,
            "maximum": 199,
            "description": (
                "The plan entry now being worked on, counted from 0. Omit to "
                "keep the current step, also when the plan edit moves it; null "
                "clears it."
            ),
        },
    },
    "required": ["session_id", "expected_revision"],
}
ADD_GOAL_NOTE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "text": {"type": "string", "minLength": 1, "maxLength": 4000},
        "release_condition": {
            "type": "object",
            "description": (
                "Machine-checkable condition that retires this note, required "
                "when the note stops or gates work. kind is one of until_time "
                "(at), until_path_exists (path), until_work_item (item_id plus "
                "stage, status, closed or ruling), until_goal_status "
                "(statuses, optional goal_id), until_note_superseded."
            ),
        },
        "standing": {
            "type": "boolean",
            "description": (
                "True for a rule every later turn of the goal must follow. "
                "Default false: a one-off note, archived once the turn that "
                "heard it completes."
            ),
        },
    },
    "required": ["session_id", "text"],
}
GOAL_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "action": {
            "type": "string",
            "enum": ["start", "pause", "resume", "cancel", "block", "complete"],
        },
        "reason": {"type": "string", "maxLength": 2000},
        "completion_summary": {"type": "string", "maxLength": 20000},
        "completion_evidence": {
            "type": "array",
            "items": {"type": "object"},
            "maxItems": 200,
        },
    },
    "required": ["session_id", "expected_revision", "action"],
}
HANDOFF_GOAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "reason": {"type": "string", "minLength": 1, "maxLength": 2000},
        "checkpoint": {"type": "string", "maxLength": 4000},
        "max_steps": {"type": "integer", "minimum": 1, "maximum": 100},
        "max_time_seconds": {"type": "integer", "minimum": 1800, "maximum": 86400},
    },
    "required": ["session_id", "expected_revision", "reason"],
}
SUBAGENT_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"subagent_id": {"type": "string", "minLength": 1, "maxLength": 200}},
    "required": ["subagent_id"],
}
START_SUBAGENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "task": {"type": "string", "minLength": 1, "maxLength": 20_000},
        "goal": subagent_goal_schema(),
        "name": {"type": "string", "minLength": 1, "maxLength": 120},
        "context": {"type": "string", "maxLength": 40_000},
        "capabilities": subagent_capabilities_schema(),
        "reasoning_effort": {"type": "string", "enum": list(REASONING_EFFORTS)},
        "tier": {"type": "string", "enum": list(SUBAGENT_TIERS)},
        "request_id": {"type": "string", "minLength": 8, "maxLength": 120},
    },
    "required": ["session_id", "task", "goal", "request_id"],
}
UPDATE_SUBAGENT_GOAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **SUBAGENT_TARGET_SCHEMA["properties"],
        "expected_goal_revision": {"type": "integer", "minimum": 0},
        **subagent_goal_schema()["properties"],
    },
    "required": ["subagent_id", "expected_goal_revision"],
}
NATIVE_SUBAGENT_TARGET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "turn_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "task_id": {"type": "string", "minLength": 1, "maxLength": 500},
    },
    "required": ["turn_id", "task_id"],
}
SUBAGENT_LIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **PAGE_SCHEMA["properties"],
        "parent_session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "native_turn_offset": {"type": "integer", "minimum": 0},
    },
}
QUEUE_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 0},
        "action": {
            "type": "string",
            "enum": ["pause", "resume", "remove", "clear", "retry", "reorder", "edit"],
        },
        "item_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "order": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "text": {"type": "string", "minLength": 1, "maxLength": 20000},
    },
    "required": ["session_id", "expected_revision", "action"],
}
MANAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "operation": {"type": "string", "minLength": 1},
        "arguments": {"type": "object"},
    },
    "required": ["operation", "arguments"],
}
CREATE_GOAL_CHILD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {**CHAT_TARGET_SCHEMA["properties"], **GOAL_CREATE_FIELDS},
    "required": ["session_id", "objective", "completion_criteria"],
}
CREATE_SCHEDULE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "interval_seconds": {"type": "integer", "minimum": 3600, "maximum": 2592000},
    },
    "required": ["session_id", "interval_seconds"],
}
SET_SCHEDULE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **CHAT_TARGET_SCHEMA["properties"],
        "expected_revision": {"type": "integer", "minimum": 1},
        "enabled": {"type": "boolean"},
    },
    "required": ["session_id", "expected_revision", "enabled"],
}


def _text(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise ValueError(f"provide {label} of 1 to {limit} characters")
    return value.strip()


_BUTLER_NOTE_VIEW = 20
# Pending items of each kind that one attention read lists.
_ATTENTION_LIMIT = 100
_BUTLER_NOTE_CHARACTERS = 600


def _goal_view(goal: ChatGoal) -> dict[str, Any]:
    """A goal for Butler, bounded: its newest supervisor notes clipped, and
    without the delivery log Core keeps for running turns."""

    from .butler_independent_review import STAGE_HANDOFFS_KEY

    view = goal.model_dump(mode="json", exclude={"guidance_changes"})
    notes = view.pop("supervisor_notes", [])
    view["supervisor_note_count"] = len(notes)
    view["supervisor_notes"] = [
        {
            **note,
            "text": note["text"]
            if len(note["text"]) <= _BUTLER_NOTE_CHARACTERS
            else note["text"][: _BUTLER_NOTE_CHARACTERS - 1] + "…",
        }
        for note in notes[-_BUTLER_NOTE_VIEW:]
    ]
    # One-off notes are archived routinely; their texts would swell every read.
    archive = view["metadata"].pop(PRUNED_NOTES_KEY, None)
    if isinstance(archive, list):
        view["archived_supervisor_note_count"] = len(archive)
    # Each handoff keeps its review and note; a read needs only where it went.
    handoffs = view["metadata"].get(STAGE_HANDOFFS_KEY)
    if isinstance(handoffs, list):
        view["metadata"][STAGE_HANDOFFS_KEY] = [
            {
                **{
                    key: item.get(key)
                    for key in ("item_id", "stage", "at", "session_id")
                },
                "verdict": (item.get("review") or {}).get("verdict"),
                "unproven_reason": item.get("unproven_reason"),
            }
            for item in handoffs
        ]
    return view


def _chat_url(project_id: str, session_id: str) -> str:
    return f"/projects/{quote(project_id, safe='')}/workbench?view=chat&session={quote(session_id, safe='')}"


def _work_item_url(project_id: str, item_id: str) -> str:
    return f"/projects/{quote(project_id, safe='')}/work/{quote(item_id, safe='')}"


def _mission_url(project_id: str, run_id: str) -> str:
    return f"/projects/{quote(project_id, safe='')}/workbench?view=missions&mission={quote(run_id, safe='')}"


async def chats_titled(
    store: NebulaStore,
    project_id: str,
    terms: Sequence[str],
    *,
    offset: int,
    limit: int,
) -> list[ChatSession]:
    """Project chats whose title contains any of ``terms``, newest first.

    Each term matches literally and case-insensitively; LIKE wildcards in a
    term are escaped.
    """

    async with store.database.session() as database:
        return readable_entities(
            await database.scalars(
                select(EntityRow)
                .where(
                    EntityRow.engagement_id == project_id,
                    EntityRow.kind == ChatSession.entity_kind,
                    or_(
                        *(
                            EntityRow.payload["title"]
                            .as_string()
                            .icontains(term, autoescape=True)
                            for term in terms
                        )
                    ),
                )
                .order_by(EntityRow.created_at.desc(), EntityRow.id.desc())
                .offset(offset)
                .limit(limit)
            ),
            ChatSession,
        )


def _chat_kind(session: ChatSession) -> str:
    if is_subagent_session(session):
        return "subagent"
    if isinstance(session.metadata.get("delegated_from_goal_id"), str):
        return "goal_child"
    return "main"


def _error_detail(response: Any, fallback: str) -> str:
    """Core's own refusal text from an API error body, not its whole envelope.

    A validation list keeps each entry's location and message, never the
    submitted input it would otherwise echo.
    """

    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        # diagnostic-expected: a non-JSON error body shows no text.
        return fallback
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return (
            "; ".join(
                f"{'.'.join(str(part) for part in item.get('loc', []))}: {item.get('msg')}"
                for item in detail[:5]
                if isinstance(item, dict)
            )
            or fallback
        )
    return fallback


def goal_precondition_refusal(response: Any) -> Exception | None:
    """A goal API 409 that Core raised before writing, worded for the agent.

    Other 4xx answers can follow a partial write (a goal action's turn
    dispatch, a note's release attach), so only these exact goal refusals
    are passed on; the rest stay plain and opaque to the model.
    """

    from .chat_goals import GOAL_PRECONDITION_CONFLICTS
    from .tools import GuidedToolError

    if response.status_code != 409:
        return None
    try:
        detail = response.json().get("detail")
    except ValueError:
        # diagnostic-expected: a non-JSON error body is not a goal refusal.
        return None
    if detail not in GOAL_PRECONDITION_CONFLICTS:
        return None

    class GoalPreconditionRefused(GuidedToolError, ValueError):
        core_status_code = 409

    return GoalPreconditionRefused(
        f"Core rejected the work action (409): {detail}",
        code="goal_precondition_refused",
        category="conflict",
        problem=f"Core refused the goal change: {detail}. Nothing was changed.",
        next_action=(
            "Read the goal again: its status or revision moved, and it may "
            "already be in the state you wanted. Act only on its current status "
            "and revision."
        ),
        before_execution=True,
    )


def goal_revision_changed(expected: Any, current: int, verb: str) -> Exception:
    """Refuse a goal change read at an older revision, before anything runs.

    A running goal advances its revision on every turn, so a read can go
    stale within seconds. A plain error reached Butler as "could not
    complete" and it retried the same stale revision.
    """

    from .tools import GuidedToolError

    class GoalRevisionChanged(GuidedToolError, ValueError):
        core_status_code = 409

    shown = expected if type(expected) is int else "none"
    return GoalRevisionChanged(
        f"goal changed; read its current revision before {verb}",
        code="goal_revision_changed",
        category="conflict",
        problem=(
            f"The goal is at revision {current}, not {shown}: a running goal "
            "advances on every turn, so the revision you read is out of date. "
            "Nothing was changed."
        ),
        next_action=(
            "Read the goal again and send the change at its current revision "
            "straight away; do not resend the old revision. Your own notes and "
            "goal updates also advance it: use the revision their result returns."
        ),
        field="expected_revision",
        before_execution=True,
    )


def completion_refusal(why: str) -> Exception:
    """Core's refusal of Butler's ``complete``, with the route that unblocks it.

    The model sees this text (a plain error reaches it only as a generic
    denial), so Butler learns to obtain the review instead of stalling.
    """

    from .redaction import redact_text, sanitize_display_text
    from .tools import GuidedToolError

    reason = sanitize_display_text(redact_text(why))[:400]
    return GuidedToolError(
        "Butler cannot approve this completion: " + why,
        code="butler_completion_review_required",
        category="permission_denied",
        problem=f"Core holds this goal for closure review: {reason}.",
        next_action=(
            "Run nebula.supervisor.independent_review on this goal (offered in "
            "the scheduled Nebula-wide check hosted in the goal's project and in "
            "Butler chats there), resolve any must-dos it leaves with "
            "nebula.supervisor.must_do_resolve, or waive them with a reason "
            "through nebula.supervisor.must_do_waive when the operator allows "
            "Butler waivers, then read the goal and complete it at its current "
            "revision. If those tools are not offered here, leave "
            "the closure to that check or the operator. Do not retry complete "
            "unchanged."
        ),
        before_execution=True,
    )


class ControlAssistantWork:
    def __init__(
        self,
        store: NebulaStore,
        chat: ChatService,
        queue: ChatQueueService,
        harness: HarnessRuntimeService,
        app: FastAPI,
        token: str,
        work_service: WorkService,
        quota_observer: Any | None = None,
    ) -> None:
        self.store = store
        self.chat = chat
        self.queue = queue
        self.harness = harness
        self.app = app
        self.token = token
        self.work_service = work_service
        self.quota_observer = quota_observer
        self.goals = ChatGoalService(
            store,
            harness,
            interrupt_provider_step=getattr(chat, "interrupt_goal_step", None),
        )
        self.schedules = ChatScheduleService(store)
        self.timeline = ButlerTimeline(store)
        # An execution worker's butler.action/v1 client, through which a
        # Nebula-wide check hosted here changes other projects; None in one
        # Core process (see butler_global_capabilities.py).
        self.global_butler_actions: Any = None

    async def _project(self, project_id: str) -> Engagement:
        return await self.store.get(Engagement, project_id)

    async def _chat(self, project_id: str, session_id: Any) -> ChatSession:
        chat = await self.store.get(ChatSession, _text(session_id, "session_id", 200))
        if (
            chat.engagement_id != project_id
            or chat.metadata.get("control_assistant") is True
            or chat.metadata.get("side_chat") is True
            or chat.metadata.get("temporary_assistant") is True
        ):
            raise ValueError("choose an assistant chat from this project's work roster")
        return chat

    async def _non_subagent_chat(self, project_id: str, session_id: Any) -> ChatSession:
        session = await self._chat(project_id, session_id)
        if is_subagent_session(session):
            raise ValueError(
                "this is a delegated subagent; use subagent controls on its parent"
            )
        return session

    async def _messageable_chat(self, project_id: str, session_id: Any) -> ChatSession:
        session = await self._non_subagent_chat(project_id, session_id)
        if _chat_kind(session) == "goal_child":
            raise ValueError(
                "this is a child goal chat; message its parent main agent instead"
            )
        return session

    async def _main_ancestor(
        self, project_id: str, session: ChatSession
    ) -> ChatSession | None:
        current = session
        seen: set[str] = set()
        while _chat_kind(current) != "main":
            if not current.parent_session_id or current.id in seen:
                return None
            seen.add(current.id)
            try:
                current = await self._chat(project_id, current.parent_session_id)
            except (
                ValueError
            ):  # diagnostic-expected: stale or private lineage has no message target
                return None
        return current

    async def _message_via(
        self, project_id: str, session: ChatSession
    ) -> dict[str, Any]:
        main = await self._main_ancestor(project_id, session)
        return {
            "message_via_session_id": main.id if main else None,
            "message_via_url": _chat_url(project_id, main.id) if main else None,
        }

    async def _native_goal(self, session: ChatSession) -> dict[str, Any] | None:
        if session.backend != ChatBackend.HARNESS or not session.harness_session_id:
            return None
        try:
            snapshot = (
                await self.harness.session_activity(session.harness_session_id)
            ).goal
        except (
            NotFoundError
        ):  # diagnostic-expected: old chat may lack its harness session
            return None
        if snapshot is None:
            return None
        return {
            **snapshot.model_dump(mode="json"),
            "source": "native_harness",
            "session_id": session.id,
            "control_supported": False,
            "control_reason": "The harness owns this goal; Butler can guide or stop its chat turn.",
        }

    async def _settings_chat(self, project_id: str, session_id: Any) -> ChatSession:
        target = _text(session_id, "session_id", 200)
        if target == "self":
            matches = await self.store.find_entities(
                ChatSession,
                {},
                engagement_id=project_id,
                newest_first=True,
                limit=None,
            )
            session = next(
                (
                    item
                    for item in matches
                    if item.metadata.get("control_assistant") is True
                    and item.metadata.get("archived_at") is None
                    and not item.parent_session_id
                ),
                None,
            )
            if session is None:
                raise ValueError("Butler has no saved conversation yet")
            return session
        return await self._chat(project_id, target)

    async def chat_settings(self, project_id: str, session_id: Any) -> dict[str, Any]:
        session = await self._settings_chat(project_id, session_id)
        current = await chat_assistant_config(self.store, session)
        available = await model_choices(self.store)
        harness = None
        if current["backend"] == "harness":
            harness = await self.store.get(HarnessProfile, current["profile_id"])
        model_option = (
            next(
                (
                    item
                    for item in harness.capabilities.model_options
                    if item.model == current["model"]
                ),
                None,
            )
            if harness
            else None
        )
        project = await self._project(project_id)
        scope = (
            (await self.store.get(ScopePolicy, project.scope_policy_id))
            if project.scope_policy_id
            else None
        )
        mcp = []
        for item in await self.store.find_entities(McpServerProfile, {}, limit=None):
            if (
                not item.enabled
                or item.capabilities.checked_at is None
                or (
                    item.metadata.get("built_in") == "notebook_v1"
                    and item.metadata.get("engagement_id") != project_id
                )
            ):
                continue
            tools = usable_mcp_tools(
                item,
                bypass_permissions=bool(scope and scope.bypass_permissions),
            )
            mcp.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "description": item.description,
                    "tools": len(tools),
                    "tool_details": [
                        {"name": tool.name, "description": tool.description}
                        for tool in tools[:20]
                    ],
                    "more_tools": max(0, len(tools) - 20),
                }
            )
        hooks = (
            [
                {"id": item.id, "name": item.manifest.name}
                for item in discover_native_hooks(
                    (await resolve_workspace(self.chat.workspace_resolver, project_id))
                )
            ]
            if current["backend"] == "provider"
            else []
        )
        return {
            "session_id": session.id,
            "target": "self"
            if session.metadata.get("control_assistant") is True
            else "chat",
            "title": session.title,
            "url": _chat_url(project_id, session.id),
            "revision": session.revision,
            "task_plans": [
                item.model_dump(mode="json")
                for item in (
                    await self.store.list_session_entities(
                        ChatTaskPlan, session.id, newest_first=True, limit=10
                    )
                )
            ],
            "plan_directives": [
                item.model_dump(mode="json")
                for item in (
                    await self.store.list_session_entities(
                        ChatPlanDirective, session.id, newest_first=True, limit=10
                    )
                )
            ],
            "settings": current,
            "bound_runtime": {
                "backend": session.backend.value,
                "profile_id": session.provider_profile_id
                if session.backend == ChatBackend.PROVIDER
                else session.harness_profile_id,
                "model": session.model,
            },
            "available": {
                **available,
                "harness_reasoning_efforts": [
                    item.model_dump(mode="json")
                    for item in model_option.reasoning_efforts
                ]
                if model_option
                else [],
                "harness_service_tiers": [
                    item.model_dump(mode="json") for item in model_option.service_tiers
                ]
                if model_option
                else [],
                "harness_cyber_access_programs": model_option.cyber_access_programs
                if model_option
                else None,
                "harness_modes": harness.capabilities.modes if harness else [],
                "mcp_servers": mcp,
                "hooks": hooks,
            },
            "applies_to": "next message; queued and running turns keep their submitted settings",
        }

    async def chat_settings_many(
        self, project_id: str, session_ids: list[str]
    ) -> dict[str, Any]:
        """Read saved choices without rebuilding the global runtime catalog per chat."""

        if not 1 <= len(session_ids) <= 100 or len(set(session_ids)) != len(
            session_ids
        ):
            raise ValueError("choose 1 to 100 distinct chat session IDs")
        chats = []
        for session_id in session_ids:
            session = await self._chat(project_id, session_id)
            chats.append(
                {
                    "session_id": session.id,
                    "title": session.title,
                    "url": _chat_url(project_id, session.id),
                    "revision": session.revision,
                    "settings": (await chat_assistant_config(self.store, session)),
                    "bound_runtime": {
                        "backend": session.backend.value,
                        "profile_id": session.provider_profile_id
                        if session.backend == ChatBackend.PROVIDER
                        else session.harness_profile_id,
                        "model": session.model,
                    },
                }
            )
        return {"chats": chats}

    async def assistant_defaults(self, project_id: str) -> dict[str, Any]:
        project = await self._project(project_id)
        return {
            "project_id": project.id,
            "revision": project.revision,
            "settings": project.assistant_defaults.model_dump(mode="json"),
            "available": (await model_choices(self.store)),
        }

    async def set_assistant_defaults(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        project = await self._project(project_id)
        if project.revision != arguments.get("expected_revision"):
            raise ValueError("project changed; read Assistant defaults again")
        changes = arguments.get("settings")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("choose at least one Assistant default")
        unknown = set(changes) - set(AssistantDefaults.model_fields)
        if unknown:
            raise ValueError(f"unknown Assistant defaults: {sorted(unknown)}")
        selected = AssistantDefaults.model_validate(
            {**project.assistant_defaults.model_dump(mode="json"), **changes}
        )
        if selected != project.assistant_defaults:
            project = await self.store.update(
                Engagement,
                project.id,
                {"assistant_defaults": selected.model_dump(mode="json")},
                expected_revision=project.revision,
            )
        return await self.assistant_defaults(project.id)

    async def set_chat_settings(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._settings_chat(project_id, arguments.get("session_id"))
        expected_revision = arguments.get("expected_revision")
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("read current settings and provide expected_revision")
        patch = ChatAssistantConfigPatch.model_validate(arguments.get("settings"))
        current = await chat_assistant_config(self.store, session)
        chosen = patch.model_dump(exclude_unset=True, mode="json")
        from .goal_runtime_routing import PIN_REFUSAL, runtime_locked

        if runtime_locked(session) and any(
            chosen[key] != current.get(key)
            for key in _LOCKED_RUNTIME_SETTINGS & chosen.keys()
        ):
            raise ValueError(PIN_REFUSAL)
        from .butler_goal_models import applied_policy

        if (
            _RUNTIME_SETTINGS & chosen.keys()
            and await self._is_goal_chat(session)
            and await applied_policy(self.store) is None
        ):
            # A goal Butler moves to Codex runs only on the pinned route,
            # unless the operator's Goal models setting chooses runtimes.
            routed = await self.butler_codex_route({**current, **chosen})
            chosen.update(
                {
                    key: routed[key]
                    for key in _RUNTIME_SETTINGS
                    if key in chosen or routed.get(key) != current.get(key)
                }
            )
            patch = ChatAssistantConfigPatch.model_validate(chosen)
        selected = {**current, **patch.model_dump(exclude_unset=True, mode="json")}
        if (
            session.backend == ChatBackend.PROVIDER
            and selected["backend"] == "provider"
            and (selected["profile_id"], selected["model"])
            != (session.provider_profile_id, session.model)
        ):
            preflight = await self.chat.runtime_switch_preflight(
                session.id,
                ChatRuntimeSwitchPreflightRequest(
                    provider_id=selected["profile_id"],
                    model=selected["model"],
                    tools_enabled=bool(selected["tools_enabled"]),
                    expected_session_revision=expected_revision,
                ),
            )
            if not preflight.compatible or preflight.requires_compaction_confirmation:
                raise ValueError(
                    preflight.reason or "open the chat to confirm this runtime switch"
                )
        saved = await update_chat_assistant_config(
            self.store,
            session,
            patch,
            expected_revision=expected_revision,
            workspace_resolver=self.chat.workspace_resolver,
            pin_reasoning_effort=True,
        )
        return {
            "session_id": saved.id,
            "url": _chat_url(project_id, saved.id),
            "revision": saved.revision,
            "settings": (await chat_assistant_config(self.store, saved)),
            "pending_runtime_switch": saved.metadata.get("pending_runtime_switch"),
            "applies_to": "next message; queued and running turns keep their submitted settings",
        }

    async def require_plan(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Request planning for one exact target using fresh Core revisions."""

        session = await self._chat(project_id, arguments.get("session_id"))
        kind = arguments.get("target_kind")
        target_id = _text(arguments.get("target_id"), "target_id", 200)
        expected = arguments.get("expected_revision")
        reason = _text(arguments.get("reason"), "reason", 2000)
        if len(reason) < 20:
            raise ValueError("record a concrete reason of at least 20 characters")
        target: ChatSession | ChatGoal | ChatSubagent | ChatTurn
        if kind == "agent":
            target = session
            if target_id != session.id:
                raise ValueError("agent target must be the exact session_id")
        elif kind == "goal":
            target = await self.store.get(ChatGoal, target_id)
            if target.session_id != session.id:
                raise ValueError("goal does not belong to this chat")
        elif kind == "child":
            target = await self._subagent(project_id, target_id)
            if target.child_session_id != session.id:
                raise ValueError("child target must name its child chat")
        elif kind == "turn":
            target = await self.store.get(ChatTurn, target_id)
            if target.session_id != session.id:
                raise ValueError("turn does not belong to this chat")
        else:
            raise ValueError("choose an exact agent, goal, child, or turn")
        if type(expected) is not int or target.revision != expected:
            raise ValueError(
                "target changed; read its current revision before requesting a plan"
            )
        active = await self.chat.pending_turn(session.id)
        active_harness_in_flight = False
        if (
            active is not None
            and active.backend == ChatBackend.HARNESS
            and active.harness_turn_id
        ):
            harness_turn = await self.store.get(HarnessTurn, active.harness_turn_id)
            active_harness_in_flight = harness_turn.status in {
                HarnessTurnStatus.RUNNING,
                HarnessTurnStatus.WAITING_APPROVAL,
            }
        if (
            kind == "turn"
            and active is not None
            and active.id == target_id
            and active_harness_in_flight
        ):
            raise ValueError(
                "an active harness turn cannot accept a new plan request; "
                "target its agent or goal for the next turn"
            )
        existing = [
            item
            for item in (
                await self.store.list_session_entities(ChatPlanDirective, session.id)
            )
            if item.status == "pending"
            and item.target_kind == kind
            and item.target_id == target_id
        ]
        internal_id = arguments.get("_directive_id")
        if internal_id is not None:
            internal_id = _text(internal_id, "directive id", 200)
            try:
                saved_internal = await self.store.get(ChatPlanDirective, internal_id)
            except NotFoundError:
                # diagnostic-expected: no prior directive allows one to be created.
                saved_internal = None
            if saved_internal is not None:
                if (
                    saved_internal.engagement_id != project_id
                    or saved_internal.session_id != session.id
                    or saved_internal.target_kind != kind
                    or saved_internal.target_id != target_id
                ):
                    raise ValueError("directive id is already bound to another target")
                existing = [saved_internal]
        if existing:
            directive = existing[-1]
        else:
            deferred_after_turn_id = (
                active.id if active is not None and active_harness_in_flight else None
            )
            if internal_id is None:
                pending_directive = ChatPlanDirective(
                    engagement_id=project_id,
                    session_id=session.id,
                    target_kind=kind,
                    target_id=target_id,
                    reason=reason,
                    deferred_after_turn_id=deferred_after_turn_id,
                )
            else:
                pending_directive = ChatPlanDirective(
                    id=internal_id,
                    engagement_id=project_id,
                    session_id=session.id,
                    target_kind=kind,
                    target_id=target_id,
                    reason=reason,
                    deferred_after_turn_id=deferred_after_turn_id,
                )
            directive = await self.store.create(pending_directive)
        timing = (
            "next_turn"
            if active is not None and active_harness_in_flight
            else "before_turn"
            if active is not None and active.backend == ChatBackend.HARNESS
            else "before_next_tool"
            if active is not None
            else "next_turn"
        )
        return {
            "directive": (
                await self.store.get(ChatPlanDirective, directive.id)
            ).model_dump(mode="json"),
            "timing": timing,
            "session_id": session.id,
            "target_revision": target.revision,
        }

    async def _run(self, project_id: str, run_id: Any) -> AgentRun:
        run = await self.store.get(AgentRun, _text(run_id, "run_id", 200))
        if run.engagement_id != project_id:
            raise ValueError("choose a mission from this project's work roster")
        return run

    async def catalog(self, project_id: str, operation: Any = None) -> dict[str, Any]:
        (await self._project(project_id))
        if operation is not None:
            target = _text(operation, "operation", 200)
            entry = next((item for item in _ALL_WORK_TOOLS if item[0] == target), None)
            if entry is None:
                raise ValueError("choose an operation from nebula.work.catalog")
            return {
                "name": entry[0],
                "description": entry[1],
                "parameters": entry[2],
                "read_only": entry[3],
            }
        return {
            "project_id": project_id,
            "runtimes": (await model_choices(self.store)),
            "host_admission": {
                "policy": "New chats and missions wait for host capacity. Queued means saved, not running. Work starts automatically when load recovers.",
                "status_route": "/api/v1/host-load",
                "settings_route": "/api/v1/host-pressure",
                "settings_operation": "nebula.work.host_pressure",
                "read_operation": "nebula.work.host_load",
                "calibration": self.app.state.host_load.monitor.sample().public()
                if getattr(self.app.state, "host_load", None) is not None
                else None,
            },
            "actions": [
                name for name, *_ in _ALL_WORK_TOOLS if name != "nebula.work.catalog"
            ],
            "managed_tool": "nebula.work.manage",
            "scope": "selected project; Assistant settings can attach available browser MCP tools to a chat; direct browser and notes control are not included",
        }

    async def overview(self, project_id: str) -> dict[str, Any]:
        project = await self._project(project_id)
        pending = await self.chat.pending_turns(project_id)
        attention = (await self.attention(project_id))["items"]
        chats = [
            item
            for item in (
                await self.store.find_entities(
                    ChatSession,
                    {
                        "metadata.subagent_id": None,
                        "metadata.delegated_from_goal_id": None,
                    },
                    engagement_id=project_id,
                    newest_first=True,
                    limit=80,
                )
            )
            if item.metadata.get("control_assistant") is not True
            and item.metadata.get("side_chat") is not True
            and item.metadata.get("temporary_assistant") is not True
            and _chat_kind(item) == "main"
        ]
        subagents = await self.store.find_entities(
            ChatSubagent, {}, engagement_id=project_id, newest_first=True, limit=31
        )
        native_subagents = await self._native_subagents_overview(project_id, {})
        runs = await self.store.find_entities(
            AgentRun,
            {},
            engagement_id=project_id,
            newest_first=True,
            limit=50,
        )
        return {
            "project": {
                "id": project.id,
                "name": project.name,
                "priority": "high" if marked_high(project.metadata) else "normal",
            },
            "chats": [
                {
                    "id": item.id,
                    "title": item.title,
                    "backend": item.backend.value,
                    "model": item.model,
                    "state": "working" if item.id in pending else "idle",
                    "kind": "main",
                    "goal": (await self._goal_summary(item.id)),
                    "native_harness_goal": (await self._native_goal(item)),
                    "archived": isinstance(item.metadata.get("archived_at"), str),
                    "pinned": item.metadata.get("pinned") is True,
                    "flag_color": item.metadata.get("flag_color"),
                    "priority": "high" if marked_high(item.metadata) else "normal",
                    "turn_id": pending[item.id].id if item.id in pending else None,
                    "url": _chat_url(project_id, item.id),
                }
                # High-priority chats first: Butler reviews and unblocks them
                # before the rest.
                for item in sorted(
                    chats[:30], key=lambda chat: not marked_high(chat.metadata)
                )
            ],
            "subagents": [
                (await self._subagent_summary(item)) for item in subagents[:30]
            ],
            "more_subagents": len(subagents) > 30,
            "native_subagents": native_subagents["native_subagents"],
            "next_native_turn_offset": native_subagents["next_native_turn_offset"],
            "missions": [
                {
                    "id": item.id,
                    "name": str(item.metadata.get("name") or item.objective)[:300],
                    "status": item.status.value,
                    "backend": item.backend.value,
                    "updated_at": item.updated_at.isoformat(),
                    "url": _mission_url(project_id, item.id),
                }
                for item in runs[:30]
            ],
            "more_chats": len(chats) > 30,
            "more_missions": len(runs) > 30,
            "attention": attention[:5],
            "more_attention": len(attention) > 5,
        }

    async def chats(
        self, project_id: str, offset: Any = 0, query: Any = None
    ) -> dict[str, Any]:
        """Page project conversations beyond the bounded overview roster.

        ``query`` narrows the page to chats whose title contains any of its
        whitespace-separated words, so Butler can find several named chats in
        one call whatever their status.
        """

        (await self._project(project_id))
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        if query is not None and not isinstance(query, str):
            raise ValueError("query must be text")
        terms = list(dict.fromkeys((query or "").casefold().split()))[:16]
        if terms:
            rows = await chats_titled(
                self.store, project_id, terms, offset=offset, limit=31
            )
        else:
            rows = await self.store.find_entities(
                ChatSession,
                {},
                engagement_id=project_id,
                newest_first=True,
                offset=offset,
                limit=31,
            )
        chats = [
            {
                "id": item.id,
                "title": item.title,
                "revision": item.revision,
                "archived": isinstance(item.metadata.get("archived_at"), str),
                "pinned": item.metadata.get("pinned") is True,
                "priority": "high" if marked_high(item.metadata) else "normal",
                "flag_color": item.metadata.get("flag_color"),
                "url": _chat_url(project_id, item.id),
            }
            for item in rows[:30]
            if item.metadata.get("control_assistant") is not True
            and item.metadata.get("side_chat") is not True
            and item.metadata.get("temporary_assistant") is not True
            and _chat_kind(item) == "main"
        ]
        result: dict[str, Any] = {
            "project_id": project_id,
            "chats": chats,
            "next_offset": offset + 30 if len(rows) > 30 else None,
        }
        if terms:
            result["query_terms"] = terms
        return result

    async def work_items(self, project_id: str, offset: Any = 0) -> dict[str, Any]:
        """Page saved Work board items inside the selected project."""

        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        return await self.work_service.agent_list_page(
            project_id, offset=offset, envelope={"project_id": project_id}
        )

    async def work_item(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        item_id = _text(arguments.get("item_id"), "item_id", 200)
        offset = arguments.get("description_offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("description_offset must be a nonnegative integer")
        return await self.work_service.agent_get_item(
            project_id,
            item_id,
            description_offset=offset,
            envelope={
                "project_id": project_id,
                "url": _work_item_url(project_id, item_id),
            },
        )

    async def work_setting(self, project_id: str) -> dict[str, Any]:
        project = await self._project(project_id)
        return {
            "project_id": project_id,
            "enabled": project.work_enabled,
            "revision": project.revision,
            "url": f"/projects/{quote(project_id, safe='')}/work",
        }

    async def set_work_setting(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _validate_work_item_arguments(arguments, WORK_SETTING_SCHEMA)
        current = await self._project(project_id)
        if current.revision != arguments["expected_revision"]:
            raise ValueError(
                "project Work setting changed; read its current revision before updating"
            )
        request = WorkSettingPatch.model_validate(arguments)
        saved = await self._request(
            "PATCH",
            f"/api/v1/engagements/{quote(project_id, safe='')}/work/setting",
            request.model_dump(mode="json", exclude_unset=True),
        )
        observed = await self.work_setting(project_id)
        return {
            **observed,
            "saved": observed["enabled"] == request.enabled
            and observed["revision"] == saved["revision"],
        }

    async def work_stages(self, project_id: str) -> dict[str, Any]:
        project = await self._project(project_id)
        effective, source = await self.work_service.effective_stages(project)
        schema = await self.work_service.effective_schema(project)
        rollup = await self.work_service.stage_rollup(project_id)
        return {
            "project_id": project_id,
            # The project's own schema; set_work_stages replaces only these.
            "stages": [stage.model_dump(mode="json") for stage in project.work_stages],
            "kinds": [kind.model_dump(mode="json") for kind in project.work_kinds],
            "outcomes": [
                outcome.model_dump(mode="json") for outcome in project.work_outcomes
            ],
            # What its board uses: its own, else its nearest parent's.
            "effective_stages": [stage.model_dump(mode="json") for stage in effective],
            "effective_kinds": [kind.model_dump(mode="json") for kind in schema.kinds],
            "effective_outcomes": [
                outcome.model_dump(mode="json") for outcome in schema.outcomes
            ],
            "schema_rules": WORK_SCHEMA_RULES,
            # Derived by Core from open items; never set by hand.
            "project_stage": rollup.stage,
            "project_stage_leads": [
                lead.model_dump(mode="json") for lead in rollup.leads
            ],
            "project_finished": rollup.finished,
            "stage_summaries": {
                stage.key: project.butler_stage_summaries.get(stage.key)
                for stage in effective
            },
            "inherited_from": (
                {"project_id": source.id, "name": source.name} if source else None
            ),
            "revision": project.revision,
            "url": f"/projects/{quote(project_id, safe='')}/work?stages=edit",
        }

    async def set_work_stages(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _validate_work_item_arguments(arguments, WORK_STAGES_SCHEMA)
        current = await self._project(project_id)
        if current.revision != arguments["expected_revision"]:
            raise ValueError(
                "project Work stages changed; read its current revision before updating"
            )
        request = WorkStagesPatch.model_validate(arguments)
        saved = await self._request(
            "PATCH",
            f"/api/v1/engagements/{quote(project_id, safe='')}/work/stages",
            request.model_dump(mode="json", exclude_unset=True),
        )
        observed = await self.work_stages(project_id)
        expected_saved = {
            "stages": [stage.model_dump(mode="json") for stage in request.stages],
            **(
                {"kinds": [kind.model_dump(mode="json") for kind in request.kinds]}
                if request.kinds is not None
                else {}
            ),
            **(
                {
                    "outcomes": [
                        item.model_dump(mode="json") for item in request.outcomes
                    ]
                }
                if request.outcomes is not None
                else {}
            ),
        }
        return {
            **observed,
            "saved": all(
                observed[key] == value for key, value in expected_saved.items()
            )
            and observed["revision"] == saved["revision"],
        }

    async def set_stage_summaries(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        data = ButlerStageSummariesWrite.model_validate(arguments)
        project = await self.work_service.save_butler_stage_summaries(project_id, data)
        return {
            "project_id": project_id,
            "revision": project.revision,
            "stage_summaries": project.butler_stage_summaries,
        }

    async def work_updates(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _validate_work_item_arguments(arguments, WORK_UPDATES_SCHEMA)
        item_id = _text(arguments["item_id"], "item_id", 200)
        return await self.work_service.agent_updates_page(
            project_id,
            item_id,
            offset=arguments.get("offset", 0),
            envelope={
                "project_id": project_id,
                "item_id": item_id,
                "url": _work_item_url(project_id, item_id),
            },
        )

    async def work_update(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _validate_work_item_arguments(arguments, WORK_UPDATE_SCHEMA)
        item_id = _text(arguments["item_id"], "item_id", 200)
        update_id = _text(arguments["update_id"], "update_id", 200)
        return await self.work_service.agent_get_update(
            project_id,
            item_id,
            update_id,
            field=arguments.get("field", "summary"),
            content_offset=arguments.get("content_offset", 0),
            envelope={
                "project_id": project_id,
                "item_id": item_id,
                "url": _work_item_url(project_id, item_id),
            },
        )

    async def create_work_item(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        (await self._project(project_id))
        _validate_work_item_arguments(arguments, WORK_ITEM_CREATE_SCHEMA)
        request = WorkCreate.model_validate(
            {**arguments, "status": arguments.get("status", "ready")}
        )
        refuse_agent_needs_you(request.title)
        created = await self._request(
            "POST",
            f"/api/v1/engagements/{quote(project_id, safe='')}/work",
            request.model_dump(mode="json"),
        )
        return await self.work_item(project_id, {"item_id": created["id"]})

    async def update_work_item(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _validate_work_item_arguments(arguments, WORK_ITEM_UPDATE_SCHEMA)
        item_id = _text(arguments.get("item_id"), "item_id", 200)
        current = await self.work_service.get(project_id, item_id)
        expected = arguments.get("expected_revision")
        if type(expected) is not int or current.revision != expected:
            raise ValueError(
                "work item changed; read its current revision before updating"
            )
        changes = {key: value for key, value in arguments.items() if key != "item_id"}
        if set(changes) == {"expected_revision"}:
            raise ValueError("provide a Work item field to update")
        request = WorkPatch.model_validate(changes)
        if request.title is not None and not is_needs_you_title(current.title):
            refuse_agent_needs_you(request.title)
        await self._request(
            "PATCH",
            f"/api/v1/engagements/{quote(project_id, safe='')}/work/{quote(item_id, safe='')}",
            request.model_dump(mode="json", exclude_unset=True),
            headers={WORK_ACTOR_HEADER: "butler"},
        )
        return await self.work_item(project_id, {"item_id": item_id})

    async def check_in_work_item(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _validate_work_item_arguments(arguments, WORK_ITEM_CHECK_IN_SCHEMA)
        item_id = _text(arguments.get("item_id"), "item_id", 200)
        (await self.work_service.get(project_id, item_id))
        request = WorkCheckIn.model_validate(
            {key: value for key, value in arguments.items() if key != "item_id"}
        )
        saved = await self._request(
            "POST",
            f"/api/v1/engagements/{quote(project_id, safe='')}/work/{quote(item_id, safe='')}/updates",
            request.model_dump(mode="json", exclude_unset=True),
            headers={WORK_ACTOR_HEADER: "butler"},
        )
        current = await self.work_service.get(project_id, item_id)
        return {
            "project_id": project_id,
            "item_id": item_id,
            "update_id": saved["id"],
            "status": current.status,
            "revision": current.revision,
            "url": _work_item_url(project_id, item_id),
            "saved": True,
        }

    async def host_load(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Fetch current Core host calibration on every invocation."""

        (await self._project(project_id))
        return await self._request("GET", "/api/v1/host-load", {})

    async def host_pressure(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        await self._project(project_id)
        return await self._request("GET", "/api/v1/host-pressure", {})

    async def host_cpu_budget(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        (await self._project(project_id))
        return await self._request("GET", "/api/v1/host-cpu-budget", {})

    async def harness_quota(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Read a configured harness's measured account window for agents."""

        (await self._project(project_id))
        profile = await self._quota_profile(
            _text(arguments.get("profile_id"), "profile_id", 200)
        )
        if not profile.enabled:
            raise ValueError(
                "choose an enabled harness profile from the runtime catalog"
            )
        if self.quota_observer is None:
            return {
                "profile_id": profile.id,
                "state": "unavailable",
                "detail": "Quota reads are unavailable in this Core.",
                "snapshots": [],
            }
        read = await self.quota_observer.refresh(
            profile.id, force=arguments.get("refresh") is True
        )
        return {
            "profile_id": profile.id,
            "profile_name": profile.name,
            "harness_kind": profile.kind.value,
            **read.model_dump(mode="json"),
        }

    async def _quota_profile(self, reference: str) -> HarnessProfile:
        """The harness profile an ID, or a unique exact profile name, names.

        Butler's mandate names profiles by name and the IDs appear only in
        the runtime catalog, so a name is resolved rather than refused as
        "unavailable".
        """

        from .tools import GuidedToolError

        try:
            return await self.store.get(HarnessProfile, reference)
        except NotFoundError:
            # diagnostic-expected: a name instead of an ID is resolved below.
            pass
        profiles = await self.store.find_entities(HarnessProfile, {}, limit=500)
        named = [
            item
            for item in profiles
            if item.name.casefold() == reference.strip().casefold()
        ]
        if len(named) == 1:
            return named[0]
        enabled = ", ".join(
            f"{item.id} ({item.name}, {item.kind.value})"
            for item in profiles
            if item.enabled
        )
        raise GuidedToolError(
            "no unique harness profile matches the given profile_id",
            code="harness_profile_not_found",
            category="invalid_arguments",
            problem=(
                "Several harness profiles share that name."
                if named
                else "No harness profile has that ID or name."
            ),
            next_action=f"Pass profile_id as one of these enabled profile IDs: {enabled}."[
                :1000
            ],
            field="profile_id",
            before_execution=True,
        )

    async def chat_detail(self, project_id: str, session_id: Any) -> dict[str, Any]:
        session = await self._chat(project_id, session_id)
        messages = await self.store.recent_chat_messages(session.id)
        pending = await self.chat.pending_turn(session.id)
        queue = await self.queue.get(session.id)
        harness_turns = await self.store.find_entities(
            HarnessTurn,
            {"chat_session_id": session.id},
            engagement_id=project_id,
            newest_first=True,
            limit=10,
        )
        return {
            "id": session.id,
            "title": session.title,
            "url": _chat_url(project_id, session.id),
            "backend": session.backend.value,
            "model": session.model,
            "kind": _chat_kind(session),
            "parent_session_id": session.parent_session_id,
            "parent_url": (
                _chat_url(project_id, session.parent_session_id)
                if session.parent_session_id
                else None
            ),
            **(await self._message_via(project_id, session)),
            "subagent_id": session.metadata.get("subagent_id"),
            "delegated_from_goal_id": session.metadata.get("delegated_from_goal_id"),
            "goal": (await self._goal_summary(session.id)),
            "native_harness_goal": (await self._native_goal(session)),
            "revision": session.revision,
            "archived": isinstance(session.metadata.get("archived_at"), str),
            "pinned": session.metadata.get("pinned") is True,
            "priority": "high" if marked_high(session.metadata) else "normal",
            "flag_color": session.metadata.get("flag_color"),
            "task_plans": [
                item.model_dump(mode="json")
                for item in (
                    await self.store.list_session_entities(
                        ChatTaskPlan, session.id, newest_first=True, limit=10
                    )
                )
            ],
            "plan_directives": [
                item.model_dump(mode="json")
                for item in (
                    await self.store.list_session_entities(
                        ChatPlanDirective, session.id, newest_first=True, limit=10
                    )
                )
            ],
            "pending_turn": {
                "id": pending.id,
                "status": pending.status.value,
                "harness_turn_id": pending.harness_turn_id,
            }
            if pending
            else None,
            "queued_follow_ups": [
                {"id": item.get("id"), "status": item.get("status")}
                for item in queue.items
                if item.get("status") not in {"complete", "cancelled"}
            ][:20],
            "recent_messages": [
                {
                    "id": item.id,
                    "role": item.role.value,
                    "content": item.content[:2000],
                }
                for item in messages[-8:]
                if item.role.value in {"user", "assistant"}
            ],
            "recent_harness_turns": [
                {
                    "id": item.id,
                    "status": item.status.value,
                    "revision": item.revision,
                    "retry_of_turn_id": item.metadata.get("retry_of_turn_id"),
                }
                for item in harness_turns
            ],
        }

    async def chat_messages(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Page active transcript previews to choose an exact saved user message."""

        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        cursor = arguments.get("before_message_id")
        if cursor is not None:
            cursor = _text(cursor, "before_message_id", 200)
        page = await self.chat.session_messages_page(
            session.id, limit=30, before_message_id=cursor
        )
        active = [
            item
            for item in page
            if item.role in {ChatRole.USER, ChatRole.ASSISTANT}
            and not message_is_replaced(item)
        ]
        return {
            "session_id": session.id,
            "revision": session.revision,
            "url": _chat_url(project_id, session.id),
            "messages": [
                {
                    "id": item.id,
                    "sequence": item.sequence,
                    "role": item.role.value,
                    "content_preview": item.content[:500],
                    "content_truncated": len(item.content) > 500,
                }
                for item in active
            ],
            "next_before_message_id": page[0].id if len(page) == 30 else None,
        }

    async def _goal_summary(self, session_id: str) -> dict[str, Any] | None:
        try:
            goal = await self.goals.read(session_id)
        except NotFoundError:  # diagnostic-expected: most chats have no goal
            return None
        return {
            "id": goal.id,
            "status": goal.status.value,
            "objective": goal.objective[:500],
            "current_step": goal.current_step,
            "plan_steps": len(goal.plan),
            "blocked_reason": goal.blocked_reason,
            "operator_block_reason": goal.operator_block_reason,
            "completion_requires_review": goal.completion_requires_review,
            "awaiting_completion_review": goal.awaiting_completion_review,
            "revision": goal.revision,
        }

    async def goals_overview(self, project_id: str, offset: Any = 0) -> dict[str, Any]:
        (await self._project(project_id))
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        goals = await self.store.find_entities(
            ChatGoal,
            {},
            engagement_id=project_id,
            newest_first=True,
            offset=offset,
            limit=31,
        )
        items = []
        for goal in goals[:30]:
            try:
                session = await self._chat(project_id, goal.session_id)
            except (
                ValueError
            ):  # diagnostic-expected: private assistant sessions are not work targets
                continue
            items.append(
                {
                    "session_id": session.id,
                    "title": session.title,
                    "kind": _chat_kind(session),
                    "parent_session_id": session.parent_session_id,
                    "parent_url": (
                        _chat_url(project_id, session.parent_session_id)
                        if session.parent_session_id
                        else None
                    ),
                    **(await self._message_via(project_id, session)),
                    "url": _chat_url(project_id, session.id),
                    **((await self._goal_summary(session.id)) or {}),
                }
            )
        harness_chats = await self.store.find_entities(
            ChatSession,
            {"backend": ChatBackend.HARNESS},
            engagement_id=project_id,
            newest_first=True,
            offset=offset,
            limit=31,
        )
        native_goals = []
        for session in harness_chats[:30]:
            try:
                (await self._chat(project_id, session.id))
            except (
                ValueError
            ):  # diagnostic-expected: private chats are not work targets
                continue
            snapshot = await self._native_goal(session)
            if snapshot is not None:
                native_goals.append(
                    {
                        "title": session.title,
                        "kind": _chat_kind(session),
                        "parent_session_id": session.parent_session_id,
                        **(await self._message_via(project_id, session)),
                        "url": _chat_url(project_id, session.id),
                        **snapshot,
                    }
                )
        return {
            "project_id": project_id,
            "goals": items,
            "next_offset": offset + 30 if len(goals) > 30 else None,
            "native_harness_goals": native_goals,
            "next_native_offset": offset + 30 if len(harness_chats) > 30 else None,
        }

    async def goal_detail(self, project_id: str, session_id: Any) -> dict[str, Any]:
        session = await self._chat(project_id, session_id)
        try:
            goal = await self.goals.read(session.id)
        except NotFoundError:
            snapshot = await self._native_goal(session)
            if snapshot is None:
                raise
            return {
                "session_id": session.id,
                "title": session.title,
                "kind": _chat_kind(session),
                "parent_session_id": session.parent_session_id,
                "parent_url": (
                    _chat_url(project_id, session.parent_session_id)
                    if session.parent_session_id
                    else None
                ),
                **(await self._message_via(project_id, session)),
                "url": _chat_url(project_id, session.id),
                "goal": None,
                "native_harness_goal": snapshot,
                "children": [],
            }
        children = await self.goals.list_children(session.id)
        return {
            "session_id": session.id,
            "title": session.title,
            "kind": _chat_kind(session),
            "parent_session_id": session.parent_session_id,
            "parent_url": (
                _chat_url(project_id, session.parent_session_id)
                if session.parent_session_id
                else None
            ),
            **(await self._message_via(project_id, session)),
            "url": _chat_url(project_id, session.id),
            "goal": _goal_view(goal),
            "native_harness_goal": (await self._native_goal(session)),
            "children": [
                {
                    "session_id": item.session_id,
                    "objective": item.objective[:500],
                    "status": item.status.value,
                    "current_step": item.current_step,
                    "revision": item.revision,
                    "url": _chat_url(project_id, item.session_id),
                }
                for item in children
            ],
        }

    async def create_goal(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._chat(project_id, arguments.get("session_id"))
        body = GoalCreate.model_validate(
            {key: value for key, value in arguments.items() if key != "session_id"}
        )
        await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/goal",
            body.model_dump(mode="json"),
        )
        return await self.goal_detail(project_id, session.id)

    async def create_goal_conversation(
        self,
        project_id: str,
        arguments: dict[str, Any],
        *,
        main: GoalModelRuntime | None = None,
        subagents: GoalModelRuntime | None = None,
    ) -> dict[str, Any]:
        """``main`` and ``subagents`` are the operator's saved runtimes for a goal
        Core opens, used exactly as saved. They are never tool arguments."""

        body = await self._goal_conversation_body(
            project_id,
            arguments,
            main=main,
            subagents=subagents,
            butler_initiated=True,
        )
        result = await self._request(
            "POST", "/api/v1/chat/goal-conversations", body.model_dump(mode="json")
        )
        detail = await self.goal_detail(project_id, result["session"]["id"])
        if result.get("already_exists"):
            # An open goal already holds this dedupe_key: join it, do not start another.
            return {**detail, "already_exists": True}
        return detail

    async def _goal_conversation_body(
        self,
        project_id: str,
        arguments: dict[str, Any],
        *,
        main: GoalModelRuntime | None = None,
        subagents: GoalModelRuntime | None = None,
        **extra: Any,
    ) -> GoalConversationCreate:
        (await self._project(project_id))
        from .butler_goal_models import default_goal_runtime

        configured = await default_goal_runtime(self.store)
        effort_chosen = bool(arguments.get("reasoning_effort"))
        if main is not None:
            arguments = {
                **arguments,
                "backend": main.backend,
                "profile_id": main.profile_id,
                "model": main.model,
                (
                    "harness_reasoning_effort"
                    if main.backend == "harness"
                    else "reasoning_effort"
                ): main.effort,
            }
        if {"backend", "profile_id", "model"} & arguments.keys():
            backend, profile_id, model = await self._runtime(arguments)
        elif configured is not None:
            # The operator's Goal models setting: a new goal starts on its
            # default row; routing moves it to its stage's row later.
            backend, profile_id, model = (
                configured.backend,
                configured.profile_id,
                configured.model,
            )
            arguments = {
                **arguments,
                **(
                    {
                        "harness_reasoning_effort": arguments.get(
                            "harness_reasoning_effort"
                        )
                        or configured.effort
                    }
                    if configured.backend == "harness"
                    else {
                        "reasoning_effort": arguments.get("reasoning_effort")
                        or configured.effort
                    }
                ),
            }
        else:
            preferred = arguments.get("preferred_harness_id")
            requested_effort = arguments.get("harness_reasoning_effort")
            profile_id = (
                await self.butler_goal_harness(
                    project_id,
                    preferred if isinstance(preferred, str) else None,
                    effort=(
                        requested_effort if isinstance(requested_effort, str) else None
                    ),
                )
            ).id
            backend, model = "harness", BUTLER_GOAL_MODEL
        selected = {
            "backend": backend,
            "profile_id": profile_id,
            "model": model,
            "harness_reasoning_effort": arguments.get("harness_reasoning_effort"),
            "harness_cyber_access_program": (
                main.cyber_access_program
                if main is not None
                else configured.cyber_access_program
                if configured is not None
                and (configured.backend, configured.profile_id, configured.model)
                == (backend, profile_id, model)
                else None
            ),
        }
        # With Goal models applied the operator's rows choose every runtime;
        # otherwise a Codex goal keeps Core's built-in route.
        runtime = (
            selected
            if configured is not None or main is not None
            else await self.butler_codex_route(selected)
        )
        allow_subagents = arguments.get("allow_subagents") is True
        fields = {
            key: value
            for key, value in arguments.items()
            if key in GoalCreate.model_fields
        }
        goal = GoalCreate.model_validate(fields)
        # A goal is work: without tools a harness goal has no shell, workspace
        # or command runtime, and that choice is frozen on its session.
        enabled = arguments.get("tools_enabled", True)
        if type(enabled) is not bool:
            raise ValueError("tools_enabled must be true or false")
        harness = backend == "harness"
        body = GoalConversationCreate(
            engagement_id=project_id,
            backend=ChatBackend(backend),
            provider_id=None if harness else profile_id,
            harness_profile_id=profile_id if harness else None,
            model=runtime["model"],
            reasoning_effort=None if harness else arguments.get("reasoning_effort"),
            reasoning_effort_pinned=effort_chosen and not harness,
            harness_reasoning_effort=runtime["harness_reasoning_effort"],
            harness_cyber_access_program=runtime["harness_cyber_access_program"],
            tools_enabled=enabled,
            # A harness goal's subagents run on its own account and model,
            # unless Core's caller chose their runtime.
            **(
                {
                    f"subagent_{subagents.backend}_id": subagents.profile_id,
                    "subagent_model": subagents.model,
                }
                if allow_subagents and subagents is not None
                else {
                    "subagent_harness_id": profile_id,
                    "subagent_model": runtime["model"],
                }
                if allow_subagents and harness
                else {}
            ),
            **extra,
            **{
                key: value
                for key, value in arguments.items()
                if key
                in {
                    "planning_enabled",
                    "mcp_server_ids",
                    "excluded_mcp_server_ids",
                    "mcp_context_mode",
                    "allow_subagents",
                    "allow_agent_messaging",
                    "max_active_subagents",
                    "subagent_reasoning_effort",
                    "butler_recovery_case_id",
                    "butler_recovery_source_goal_id",
                    "dedupe_key",
                }
            },
            **goal.model_dump(),
        )
        return body

    async def _is_goal_chat(self, session: ChatSession) -> bool:
        if session.metadata.get("control_assistant") is True:
            return False
        try:
            await self.goals.read(session.id)
        except NotFoundError:  # diagnostic-expected: most chats have no goal
            return False
        return True

    async def butler_codex_route(self, selected: dict[str, Any]) -> dict[str, Any]:
        """Put a Butler-chosen Codex runtime on gpt-6-sol with Daybreak Blue.

        ``selected`` holds Assistant settings keys. A harness or subagent
        harness that is Codex gets the pinned model and cyber access. Its
        effort is the one ``selected`` names, when the model advertises it,
        or ``BUTLER_GOAL_EFFORT``; any other runtime is returned unchanged.
        """

        routed = dict(selected)
        if routed.get("backend") == "harness" and routed.get("profile_id"):
            profile = await self.store.get(HarnessProfile, routed["profile_id"])
            if profile.kind == HarnessKind.CODEX_APP_SERVER:
                option = next(
                    (
                        item
                        for item in profile.capabilities.model_options
                        if item.model == BUTLER_GOAL_MODEL
                    ),
                    None,
                )
                efforts = (
                    {item.id for item in option.reasoning_efforts} if option else set()
                )
                effort = routed.get("harness_reasoning_effort") or BUTLER_GOAL_EFFORT
                if option is None or BUTLER_GOAL_CYBER_ACCESS not in (
                    option.cyber_access_programs or []
                ):
                    raise ValueError(
                        f"Codex harness {profile.name!r} does not offer "
                        f"{BUTLER_GOAL_MODEL} with Daybreak Blue; Butler goals on "
                        "Codex run only on that route"
                    )
                if effort not in efforts:
                    raise ValueError(
                        f"Codex harness {profile.name!r} does not offer {effort!r} "
                        f"effort for {BUTLER_GOAL_MODEL}; choose one of "
                        f"{', '.join(sorted(efforts)) or 'none advertised'}"
                    )
                routed.update(
                    model=BUTLER_GOAL_MODEL,
                    harness_reasoning_effort=effort,
                    harness_cyber_access_program=BUTLER_GOAL_CYBER_ACCESS,
                )
        child = routed.get("subagent_harness_profile_id")
        if child:
            profile = await self.store.get(HarnessProfile, child)
            if profile.kind == HarnessKind.CODEX_APP_SERVER:
                routed["subagent_model"] = BUTLER_GOAL_MODEL
        return routed

    async def butler_goal_harness(
        self,
        project_id: str,
        preferred_id: str | None = None,
        *,
        effort: str | None = None,
    ) -> HarnessProfile:
        """The Codex account a Butler goal runs on.

        It must advertise ``gpt-6-sol`` with ``effort`` (default
        ``BUTLER_GOAL_EFFORT``) and Daybreak Blue, may
        work with gateway tools in this project, and have confirmed included
        usage or credits. Butler's own account is preferred on a tie;
        ``preferred_id`` defaults to the project's newest Butler chat.
        """

        from .butler_global_capabilities import measured_harness_capacity

        if preferred_id is None:
            butler_sessions = [
                session
                async for session in self.store.iter_readable_entities(
                    ChatSession, engagement_id=project_id
                )
                if session.metadata.get("control_assistant") is True
                and not session.metadata.get("archived_at")
                and not session.parent_session_id
            ]
            preferred_id = (
                max(
                    butler_sessions, key=lambda session: session.created_at
                ).harness_profile_id
                if butler_sessions
                else None
            )
        profiles = sorted(
            [item async for item in self.store.iter_readable_entities(HarnessProfile)],
            key=lambda profile: (profile.id != preferred_id, profile.id),
        )
        available: list[tuple[tuple[int, float], bool, HarnessProfile]] = []
        for profile in profiles:
            if not routable(profile) or profile.kind != HarnessKind.CODEX_APP_SERVER:
                continue
            option = next(
                (
                    item
                    for item in profile.capabilities.model_options
                    if item.model == BUTLER_GOAL_MODEL
                ),
                None,
            )
            if (
                option is None
                or BUTLER_GOAL_MODEL not in profile.capabilities.models
                or (effort or BUTLER_GOAL_EFFORT)
                not in {item.id for item in option.reasoning_efforts}
                or BUTLER_GOAL_CYBER_ACCESS not in (option.cyber_access_programs or [])
            ):
                continue
            try:
                await self.harness._validate_harness_privacy(
                    project_id,
                    profile,
                    [],
                    allow_remote_mcp=profile.privacy.auto_share_tool_results,
                    uses_gateway_tools=True,
                )
            except HarnessConfigurationError:
                # diagnostic-expected: this profile cannot use gateway tools in this project; inspect the next profile.
                continue
            capacity = await measured_harness_capacity(self, project_id, profile.id)
            if capacity is not None:
                available.append((capacity, profile.id == preferred_id, profile))
        if available:
            return min(
                available,
                key=lambda item: (-item[0][0], -item[0][1], not item[1], item[2].id),
            )[2]
        raise ValueError(
            "No authorized Codex harness has confirmed included usage or credits for "
            f"Codex {BUTLER_GOAL_MODEL} with {effort or BUTLER_GOAL_EFFORT} effort and "
            "Daybreak Blue in this project; Butler goals run only on that route"
        )

    async def _butler_may_start_goals(self, project_id: str) -> bool:
        """Whether the project's standing Butler grant covers starting goal chats.

        Delegate and Act authority let Butler start the goal chat it proposes;
        Watch and Steer leave the draft for the operator to start.
        """

        policy = await self.store.find_entity(
            ButlerAuthorityPolicy, "engagement_id", project_id
        )
        return policy is not None and policy.authority in {"delegate", "act"}

    async def propose_goal_chat(
        self,
        project_id: str,
        arguments: dict[str, Any],
        *,
        caller_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Save a Butler-proposed goal chat as a draft, or start it if delegated.

        The draft is an ordinary goal conversation, so it survives reloads and
        shows on every device. The operator starts, edits or deletes it with
        the existing goal and chat routes. Under Delegate or Act authority,
        Butler starts it immediately and reports that it started.
        """

        title = _text(arguments.get("title"), "title", 300)
        reports_to: ChatSession | None = None
        if arguments.get("reports_to_session_id") is not None:
            reports_to = await self._chat(
                project_id, arguments.get("reports_to_session_id")
            )
        butler_session: ChatSession | None = None
        if caller_session_id:
            caller = await self.store.get(ChatSession, caller_session_id)
            if (
                caller.engagement_id == project_id
                and caller.metadata.get("control_assistant") is True
            ):
                butler_session = caller
        delegated = await self._butler_may_start_goals(project_id)
        body = await self._goal_conversation_body(
            project_id,
            {
                key: value
                for key, value in arguments.items()
                if key not in {"title", "reports_to_session_id"}
            },
            butler_initiated=delegated,
            title=title,
            proposed_by_butler=True,
            butler_session_id=butler_session.id if butler_session else None,
            reports_to_session_id=reports_to.id if reports_to else None,
        )
        created = await self._request(
            "POST", "/api/v1/chat/goal-conversations", body.model_dump(mode="json")
        )
        session_id = str(created["session"]["id"])
        start_error: str | None = None
        if delegated:
            try:
                await self._request(
                    "POST",
                    f"/api/v1/chat/sessions/{quote(session_id, safe='')}/goal/actions",
                    GoalWrite(
                        expected_revision=int(created["goal"]["revision"]),
                        action="start",
                    ).model_dump(mode="json"),
                )
            except ValueError as exc:
                # diagnostic-expected: Core refused the delegated start (a
                # project hold, say); the saved draft stays for the operator
                # and the receipt reports the refusal.
                start_error = str(exc)[:500]
                draft = await self.store.get(ChatSession, session_id)
                await self.store.update(
                    ChatSession,
                    draft.id,
                    {
                        "metadata": {
                            key: value
                            for key, value in draft.metadata.items()
                            if key != "butler_initiated"
                        }
                    },
                    expected_revision=draft.revision,
                )
        started = delegated and start_error is None
        session = await self.store.get(ChatSession, session_id)
        goal = await self.goals.get(session_id)
        mcp_names = {
            item.id: item.name
            for item in await self.store.find_entities(McpServerProfile, {}, limit=None)
            if item.id in body.mcp_server_ids
        }
        client_action = {
            "kind": "goal_chat_started" if started else "goal_chat_proposal",
            "sessionId": session.id,
            "projectId": project_id,
            "title": session.title,
            "objective": goal.objective,
            "completionCriteria": list(goal.completion_criteria),
            "plan": list(goal.plan),
            "runtime": {
                "backend": body.backend.value,
                "profileId": body.provider_id or body.harness_profile_id,
                "model": body.model,
                "reasoningEffort": (
                    body.harness_reasoning_effort
                    if body.backend == ChatBackend.HARNESS
                    else body.reasoning_effort
                ),
            },
            "limits": {
                "timeBudgetSeconds": goal.time_budget_seconds,
                "tokenBudget": goal.token_budget,
                "stepBudget": goal.step_budget,
                "allowSubagents": body.allow_subagents,
                "maxActiveSubagents": body.max_active_subagents,
            },
            "toolsEnabled": body.tools_enabled,
            "tools": [
                {"id": item_id, "name": mcp_names.get(item_id, item_id)}
                for item_id in body.mcp_server_ids
            ],
            "reportsTo": (
                {
                    "sessionId": reports_to.id,
                    "title": reports_to.title,
                    "kind": "chat",
                }
                if reports_to
                else {
                    "sessionId": butler_session.id,
                    "title": butler_session.title,
                    "kind": "butler",
                }
                if butler_session
                else None
            ),
            "goalStatus": goal.status.value,
            "goalRevision": goal.revision,
            "sessionRevision": session.revision,
            "url": _chat_url(project_id, session.id),
        }
        if started:
            return {
                "state": "started",
                "operator_confirmation_required": False,
                "client_action": client_action,
                "result": (
                    "Started under this project's standing Butler authority; "
                    "tell the operator it started and where to follow it."
                ),
            }
        return {
            "state": "proposed",
            "operator_confirmation_required": True,
            "client_action": client_action,
            "result": (
                "Saved as a draft goal chat. Nothing runs until the operator "
                "presses Start; they can also edit or cancel it."
            ),
            **({"start_error": start_error} if start_error else {}),
        }

    async def update_goal(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._chat(project_id, arguments.get("session_id"))
        current = await self.goals.get(session.id)
        expected = arguments.get("expected_revision")
        if type(expected) is not int or expected != current.revision:
            raise goal_revision_changed(expected, current.revision, "editing")
        fields = set(GoalCreate.model_fields)
        changeable = {*fields, "active_plan_index"}
        if not changeable.intersection(arguments):
            raise ValueError("provide at least one goal field to change")
        body = GoalUpdate.model_validate(
            {
                **{key: getattr(current, key) for key in fields},
                **{key: value for key, value in arguments.items() if key in changeable},
                "expected_revision": expected,
            }
        )
        await self._request(
            "PATCH",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/goal",
            # An explicit null clears the active plan step, so a field nobody
            # set is left out.
            body.model_dump(mode="json", exclude_unset=True),
        )
        from .butler_review_gating import record_butler_steering

        # Rewriting a goal steers it, so this Butler can no longer approve
        # the goal's completion itself.
        await record_butler_steering(self.store, self.goals.get, session.id, "update")
        return await self.goal_detail(project_id, session.id)

    async def add_goal_note(
        self,
        project_id: str,
        arguments: dict[str, Any],
        *,
        purpose: Literal["guidance", "independent_review"] = "guidance",
    ) -> dict[str, Any]:
        """Append a supervisor note; the running turn hears it mid-turn.

        ``purpose`` is Core's, never a tool argument: only Core's independent
        review delivers a verdict into the slots reserved for one.
        """

        session = await self._chat(project_id, arguments.get("session_id"))
        goal = await self.goals.get(session.id)
        body = GoalNoteCreate.model_validate(
            {
                "text": arguments.get("text"),
                "author": "butler",
                "release_condition": arguments.get("release_condition"),
                "standing": arguments.get("standing") is True,
                "purpose": purpose,
            }
        )
        from .butler_note_release import gating_refusal

        # Core's API refuses this before saving, but its reason would reach
        # Butler only as "could not complete"; refuse here with it instead.
        # A recorded review verdict is not a gate (see ChatGoalService.add_note).
        from .butler_independent_review import is_recorded_verdict

        refused = (
            None
            if purpose == "independent_review" and is_recorded_verdict(goal, body.text)
            else gating_refusal(body.text, "butler", body.release_condition)
        )
        if refused is not None:
            raise refused
        result = await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/goal/notes",
            body.model_dump(mode="json"),
        )
        return {
            **(await self.goal_detail(project_id, session.id)),
            "note_id": result["note_id"],
            "delivery": result["delivery"],
            "pruned_note_ids": result.get("pruned_note_ids") or [],
        }

    async def goal_action(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._chat(project_id, arguments.get("session_id"))
        current = await self.goals.get(session.id)
        expected = arguments.get("expected_revision")
        if type(expected) is not int or expected != current.revision:
            raise goal_revision_changed(expected, current.revision, "acting")
        body = GoalWrite.model_validate(
            {key: value for key, value in arguments.items() if key != "session_id"}
        )
        from .butler_review_gating import (
            butler_completion_gate,
            record_butler_steering,
        )

        if body.action == "complete":
            # No self-approval: Butler may complete a goal that requires
            # review, or one Butler steered, only on a Core-recorded
            # independent review of its current proposal by a model other
            # than the goal's own; never while review must-dos are open. The
            # operator's own route is unchanged.
            approved, why = butler_completion_gate(
                current,
                session.model,
                completion_summary=body.completion_summary,
                session=session,
            )
            if not approved:
                raise completion_refusal(why)
        await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/goal/actions",
            body.model_dump(mode="json"),
        )
        if body.action != "complete":
            # A Butler that pauses, resumes, blocks or starts a goal has
            # steered it and can no longer approve its completion itself.
            await record_butler_steering(
                self.store, self.goals.get, session.id, body.action
            )
        detail = await self.goal_detail(project_id, session.id)
        if body.action in {"start", "resume"}:
            # The goal API answers success once the goal is running, whether
            # or not its turn started; say which, so Butler checks instead of
            # reporting work that is not running.
            started = await self.chat.pending_turn(session.id) is not None
            detail["turn_started"] = started
            if not started:
                detail["turn_note"] = (
                    "The goal is running but no turn has started yet. Read the "
                    "goal again shortly; Core's idle-goal pass continues it, or "
                    "pauses it if its last turn ended interrupted."
                )
        return detail

    async def handoff_goal(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        source = await self._chat(project_id, arguments.get("session_id"))
        body = GoalHandoffRequest.model_validate(
            {
                **{
                    key: value
                    for key, value in arguments.items()
                    if key != "session_id"
                },
                "butler_initiated": True,
            }
        )
        result = await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(source.id, safe='')}/goal/handoff",
            body.model_dump(mode="json"),
        )
        target = await self.goal_detail(project_id, result["session"]["id"])
        return {
            **target,
            "source_goal_id": result["source_goal"]["id"],
            "source_session_id": source.id,
            "already_exists": result["already_exists"],
        }

    async def create_goal_child(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._chat(project_id, arguments.get("session_id"))
        parent = await self.goals.get(session.id)
        if parent.status.value != "running":
            raise ValueError("start the parent goal before creating child work")
        body = GoalCreate.model_validate(
            {key: value for key, value in arguments.items() if key != "session_id"}
        )
        created = await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/goal/children",
            body.model_dump(mode="json"),
        )
        return await self.goal_detail(project_id, created["session_id"])

    async def schedule_detail(self, project_id: str, session_id: Any) -> dict[str, Any]:
        session = await self._chat(project_id, session_id)
        try:
            schedule = await self.schedules.get(session.id)
        except NotFoundError:  # diagnostic-expected: recurring work is optional
            schedule = None
        return {
            "session_id": session.id,
            "title": session.title,
            "url": _chat_url(project_id, session.id),
            "schedule": schedule.model_dump(mode="json") if schedule else None,
            "can_schedule": session.backend == ChatBackend.PROVIDER,
        }

    async def create_schedule(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        body = ScheduleCreate.model_validate(
            {"interval_seconds": arguments.get("interval_seconds")}
        )
        await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/schedule",
            body.model_dump(mode="json"),
        )
        return await self.schedule_detail(project_id, session.id)

    async def set_schedule(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        current = await self.schedules.get(session.id)
        expected = arguments.get("expected_revision")
        if type(expected) is not int or expected != current.revision:
            raise ValueError(
                "schedule changed; read its current revision before acting"
            )
        body = ScheduleWrite.model_validate(
            {
                "expected_revision": expected,
                "enabled": arguments.get("enabled"),
            }
        )
        await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/schedule/actions",
            body.model_dump(mode="json"),
        )
        return await self.schedule_detail(project_id, session.id)

    async def _subagent(self, project_id: str, subagent_id: Any) -> ChatSubagent:
        record = await self.store.get(
            ChatSubagent, _text(subagent_id, "subagent_id", 200)
        )
        if record.engagement_id != project_id:
            raise ValueError("choose a subagent from this project's work roster")
        (await self._chat(project_id, record.parent_session_id))
        return record

    async def _subagent_summary(self, record: ChatSubagent) -> dict[str, Any]:
        view = await self.chat.subagents.view(record)
        parent = await self.store.get(ChatSession, record.parent_session_id)
        return {
            "id": record.id,
            "source": "delegated_chat",
            "name": record.name,
            "task": record.task[:500],
            "status": view["status"],
            "goal": view["goal"],
            "parent_session_id": record.parent_session_id,
            "parent_title": parent.title,
            "parent_kind": _chat_kind(parent),
            **(await self._message_via(record.engagement_id, parent)),
            "child_session_id": record.child_session_id,
            "url": _chat_url(record.engagement_id, record.child_session_id),
            "revision": record.revision,
        }

    async def _native_turn(self, project_id: str, turn_id: Any) -> HarnessTurn:
        turn = await self.store.get(HarnessTurn, _text(turn_id, "turn_id", 200))
        if turn.engagement_id != project_id:
            raise ValueError("choose a native subagent from this project's work roster")
        if turn.origin == HarnessTurnOrigin.CHAT and turn.chat_session_id:
            (await self._chat(project_id, turn.chat_session_id))
        elif turn.origin == HarnessTurnOrigin.MISSION and turn.run_id:
            (await self._run(project_id, turn.run_id))
        else:
            raise ValueError("choose a chat or mission native subagent")
        return turn

    async def _native_subagent_items(self, turn: HarnessTurn) -> list[dict[str, Any]]:
        """Fold only durable native task events; provider subagents have their own rows."""

        latest: dict[str, dict[str, Any]] = {}
        cursor = 0
        while True:
            rows: Sequence[OperationEvent | RunEvent]
            if turn.origin == HarnessTurnOrigin.CHAT:
                rows = await self.store.replay_operation_events(
                    turn.id,
                    after_sequence=cursor,
                    limit=1000,
                    event_types=(
                        "harness.item_upsert",
                        "harness.item_started",
                        "harness.item_completed",
                    ),
                    payload_values={"item_kind": ("subagent",)},
                )
            else:
                rows = await self.store.replay_events(
                    turn.run_id or "",
                    after_sequence=cursor,
                    limit=1000,
                    event_type_prefix="harness.",
                    payload_values={
                        "harness_turn_id": (turn.id,),
                        "item_kind": ("subagent",),
                    },
                )
            if not rows:
                break
            for row in rows:
                payload = row.payload if isinstance(row.payload, dict) else {}
                task_id = payload.get("item_id")
                if not isinstance(task_id, str) or not task_id:
                    continue
                latest[task_id] = payload
            cursor = rows[-1].sequence
            if len(rows) < 1000:
                break
        return [
            (await self._native_subagent_summary(turn, task_id, payload))
            for task_id, payload in latest.items()
        ]

    async def _native_subagent_summary(
        self, turn: HarnessTurn, task_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self.store.get(HarnessSession, turn.harness_session_id)
        profile = await self.store.get(HarnessProfile, session.harness_profile_id)
        activity = await self.harness.session_activity(session.id)
        status = str(payload.get("item_status") or "unknown")
        can_stop = bool(
            profile.kind == HarnessKind.CLAUDE_AGENT_SDK
            and _session_native_capabilities(session, profile).subagents
            and activity.live
            and activity.turn_id == turn.id
            and status
            in {"queued", "running", "streaming", "waiting_approval", "waiting_input"}
        )
        parent = (
            (await self.store.get(ChatSession, turn.chat_session_id))
            if turn.chat_session_id
            else None
        )
        title = str(payload.get("title") or "Native subagent")[:500]
        return {
            "id": f"native:{turn.id}:{task_id}",
            "source": "native_harness",
            "turn_id": turn.id,
            "task_id": task_id,
            "name": title,
            "task": str(payload.get("summary") or title)[:500],
            "status": status,
            "parent_session_id": parent.id if parent else None,
            "parent_title": parent.title if parent else None,
            "parent_kind": _chat_kind(parent) if parent else "mission",
            **(
                (await self._message_via(turn.engagement_id, parent))
                if parent
                else {"message_via_session_id": None, "message_via_url": None}
            ),
            "run_id": turn.run_id,
            "url": (
                _chat_url(turn.engagement_id, parent.id)
                if parent
                else _mission_url(turn.engagement_id, turn.run_id or "")
            ),
            "can_stop": can_stop,
            "can_message": False,
        }

    async def _native_subagents_overview(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        native_offset = arguments.get("native_turn_offset", 0)
        if type(native_offset) is not int or native_offset < 0:
            raise ValueError("native_turn_offset must be a nonnegative integer")
        parent_id = arguments.get("parent_session_id")
        filters: dict[str, Any] = {}
        if parent_id is not None:
            parent = await self._chat(project_id, parent_id)
            filters["chat_session_id"] = parent.id
        turns = await self.store.find_entities(
            HarnessTurn,
            filters,
            engagement_id=project_id,
            newest_first=True,
            offset=native_offset,
            limit=31,
        )
        items: list[dict[str, Any]] = []
        for turn in turns[:30]:
            try:
                (await self._native_turn(project_id, turn.id))
            except ValueError:  # diagnostic-expected: private or unrelated turn
                continue
            items.extend((await self._native_subagent_items(turn)))
        return {
            "native_subagents": items,
            "next_native_turn_offset": native_offset + 30 if len(turns) > 30 else None,
        }

    async def subagents_overview(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        (await self._project(project_id))
        offset = arguments.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        parent_id = arguments.get("parent_session_id")
        filters = {}
        if parent_id is not None:
            parent = await self._chat(project_id, parent_id)
            filters["parent_session_id"] = parent.id
        records = await self.store.find_entities(
            ChatSubagent,
            filters,
            engagement_id=project_id,
            newest_first=True,
            offset=offset,
            limit=31,
        )
        native = await self._native_subagents_overview(project_id, arguments)
        return {
            "project_id": project_id,
            "parent_session_id": parent_id,
            "subagents": [
                (await self._subagent_summary(item)) for item in records[:30]
            ],
            "next_offset": offset + 30 if len(records) > 30 else None,
            **native,
        }

    async def subagent_detail(
        self, project_id: str, subagent_id: Any
    ) -> dict[str, Any]:
        record = await self._subagent(project_id, subagent_id)
        return {
            **(await self._subagent_summary(record)),
            "view": (await self.chat.subagents.view(record)),
            "parent_url": _chat_url(project_id, record.parent_session_id),
        }

    async def native_subagent_detail(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        turn = await self._native_turn(project_id, arguments.get("turn_id"))
        task_id = _text(arguments.get("task_id"), "task_id", 500)
        item = next(
            (
                row
                for row in (await self._native_subagent_items(turn))
                if row["task_id"] == task_id
            ),
            None,
        )
        if item is None:
            raise ValueError("choose a native subagent from this project's work roster")
        return item

    async def stop_native_subagent(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        item = await self.native_subagent_detail(project_id, arguments)
        if not item["can_stop"]:
            raise ValueError("this native harness subagent cannot be stopped now")
        await self._request(
            "POST",
            f"/api/v1/harness-turns/{quote(item['turn_id'], safe='')}/tasks/{quote(item['task_id'], safe='')}/stop",
            {},
        )
        return await self.native_subagent_detail(project_id, arguments)

    async def _subagent_goal_request(
        self, path: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Post a subagent goal change and pass on why Core refused it.

        Core checks these before it writes, so a refusal changed nothing.
        """

        from .tools import GuidedToolError

        class SubagentGoalRefused(GuidedToolError, ValueError):
            pass

        try:
            return await self._request("POST", path, body)
        except ValueError as exc:
            status = getattr(exc, "core_status_code", None)
            if status not in {409, 422}:
                raise
            raise SubagentGoalRefused(
                str(exc),
                code="subagent_goal_refused",
                category="conflict" if status == 409 else "invalid_arguments",
                problem=f"{str(exc)[:600]}. Nothing was changed.",
                next_action="Read the subagent and its main goal again, then act on "
                "their current state.",
                before_execution=True,
            ) from exc

    async def start_subagent(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        parent = await self._non_subagent_chat(project_id, arguments.get("session_id"))
        started = await self._subagent_goal_request(
            f"/api/v1/chat/sessions/{quote(parent.id, safe='')}/subagents",
            {key: value for key, value in arguments.items() if key != "session_id"},
        )
        return await self.subagent_detail(project_id, started["id"])

    async def update_subagent_goal(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        record = await self._subagent(project_id, arguments.get("subagent_id"))
        await self._subagent_goal_request(
            f"/api/v1/chat/sessions/{quote(record.parent_session_id, safe='')}/subagents/{quote(record.id, safe='')}/goal",
            {key: value for key, value in arguments.items() if key != "subagent_id"},
        )
        return await self.subagent_detail(project_id, record.id)

    async def stop_subagent(self, project_id: str, subagent_id: Any) -> dict[str, Any]:
        record = await self._subagent(project_id, subagent_id)
        await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(record.parent_session_id, safe='')}/subagents/{quote(record.id, safe='')}/stop",
            {},
        )
        return await self.subagent_detail(project_id, record.id)

    async def stop_subagents(
        self, project_id: str, parent_session_id: Any
    ) -> dict[str, Any]:
        parent = await self._chat(project_id, parent_session_id)
        await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(parent.id, safe='')}/subagents/stop",
            {},
        )
        return await self.subagents_overview(
            project_id, {"parent_session_id": parent.id}
        )

    async def queue_detail(self, project_id: str, session_id: Any) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, session_id)
        queue = await self.queue.get(session.id)
        return {
            "session_id": session.id,
            "url": _chat_url(project_id, session.id),
            "revision": queue.revision if (await self.queue.exists(session.id)) else 0,
            "paused": queue.paused,
            "items": [
                {
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "text": str(
                        (
                            (
                                item.get("request")
                                or item.get("original_request")
                                or {}
                            ).get("messages")
                            or [{}]
                        )[0].get("content")
                        or ""
                    )[:2000],
                    "detail": item.get("detail"),
                    "turn_id": item.get("turn_id"),
                }
                for item in queue.items
                if item.get("status") not in {"complete", "cancelled"}
            ][:20],
        }

    async def queue_action(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        current = await self.queue.get(session.id)
        revision = current.revision if (await self.queue.exists(session.id)) else 0
        expected = arguments.get("expected_revision")
        if type(expected) is not int or expected != revision:
            raise ValueError("queue changed; read its current revision before acting")
        action = arguments.get("action")
        if action not in {
            "pause",
            "resume",
            "remove",
            "clear",
            "retry",
            "reorder",
            "edit",
        }:
            raise ValueError("choose a supported queue action")
        item_id = arguments.get("item_id")
        if action in {"remove", "retry", "edit"}:
            item_id = _text(item_id, "item_id", 200)
        request = None
        if action == "edit":
            text = _text(arguments.get("text"), "text", 20000)
            item = next(
                (row for row in current.items if row.get("id") == item_id), None
            )
            if item is None:
                raise ValueError("choose a queued item from nebula.work.queue")
            original = item.get("request") or item.get("original_request")
            if not isinstance(original, dict):
                raise ValueError("this queued item cannot be edited")
            prior = ChatCompletionRequest.model_validate(original)
            if len(prior.messages) != 1 or prior.messages[0].role != ChatRole.USER:
                raise ValueError("this queued item cannot be edited")
            request = prior.model_copy(
                update={
                    "messages": [prior.messages[0].model_copy(update={"content": text})]
                }
            )
        order = arguments.get("order", [])
        if not isinstance(order, list):
            raise ValueError("order must contain queued item IDs")
        (
            await self.queue.write(
                session.id,
                QueueWrite(
                    expected_revision=revision,
                    action=action,
                    item_id=item_id,
                    order=order,
                    request=request,
                ),
            )
        )
        return await self.queue_detail(project_id, session.id)

    async def mission_detail(self, project_id: str, run_id: Any) -> dict[str, Any]:
        run = await self._run(project_id, run_id)
        tasks = await self.store.find_entities(
            Task, {"run_id": run.id}, engagement_id=project_id, limit=31
        )
        return {
            "id": run.id,
            "name": str(run.metadata.get("name") or run.objective)[:300],
            "url": _mission_url(project_id, run.id),
            "objective": run.objective[:5000],
            "status": run.status.value,
            "revision": run.revision,
            "backend": run.backend.value,
            "browser_session_id": (
                run.metadata["browser_autonomy"].get("session_id")
                if isinstance(run.metadata.get("browser_autonomy"), dict)
                else None
            ),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "tasks": [
                {"id": task.id, "title": task.title, "status": task.status.value}
                for task in tasks[:30]
            ],
            "more_tasks": len(tasks) > 30,
        }

    async def browser_sessions(
        self, project_id: str, offset: int = 0
    ) -> dict[str, Any]:
        """Page project-owned active sessions without disclosing browser contents."""
        (await self._project(project_id))
        filters = {"status": BrowserSessionStatus.ACTIVE.value}
        if os.environ.get("NEBULA_ONE_BROWSER_CUTOVER") == "1":
            filters["runtime_kind"] = "agent_security"
        rows = await self.store.find_entities(
            BrowserSession,
            filters,
            engagement_id=project_id,
            offset=offset,
            limit=51,
        )
        sessions = []
        for session in rows[:50]:
            try:
                identity = await self.store.get(BrowserIdentity, session.identity_id)
                available = identity.engagement_id == project_id
            except NotFoundError:
                # diagnostic-expected: a deleted identity leaves the session ineligible.
                available = False
            sessions.append(
                {
                    "id": session.id,
                    "name": session.name,
                    "runtime_kind": session.runtime_kind,
                    "revision": session.revision,
                    "tab_count": len(session.tabs),
                    "last_seen_at": session.last_seen_at.isoformat(),
                    "eligible_for_autonomy": available,
                }
            )
        return {
            "sessions": sessions,
            "next_offset": offset + 50 if len(rows) > 50 else None,
        }

    async def _approval(
        self, project_id: str, action_id: Any
    ) -> tuple[Approval, str, str]:
        approval = await self.store.get(Approval, _text(action_id, "action_id", 200))
        if approval.engagement_id != project_id:
            raise ValueError(
                "choose a pending approval from this project's attention list"
            )
        if approval.origin == ToolCallOrigin.CHAT and approval.chat_session_id:
            chat = await self._chat(project_id, approval.chat_session_id)
            return approval, chat.title, _chat_url(project_id, chat.id)
        if approval.origin == ToolCallOrigin.MISSION:
            run = await self._run(project_id, approval.run_id)
            return (
                approval,
                str(run.metadata.get("name") or run.objective)[:300],
                _mission_url(project_id, run.id),
            )
        raise ValueError("approval has no supported chat or mission owner")

    async def _reviewable_approval(
        self, project_id: str, action_id: Any
    ) -> tuple[Approval, str, str | None]:
        """An approval to read or resolve, including one whose owner is gone.

        A delivery left unknown can outlive its chat or mission; it still
        needs the operator's outcome, so it is readable without its owner.
        """
        try:
            return await self._approval(project_id, action_id)
        except (NotFoundError, ValueError):
            # diagnostic-expected: only a flagged delivery of this project is readable without its owner; anything else is rethrown.
            approval = await self.store.get(
                Approval, _text(action_id, "action_id", 200)
            )
            if (
                approval.engagement_id != project_id
                or approval.continuation is None
                or approval.continuation.adapter_status != "unknown"
            ):
                raise
            return approval, "Deleted chat or mission", None

    async def _question(
        self, project_id: str, action_id: Any
    ) -> tuple[HarnessInteraction, str, str]:
        question = await self.store.get(
            HarnessInteraction, _text(action_id, "action_id", 200)
        )
        if question.engagement_id != project_id:
            raise ValueError(
                "choose a pending question from this project's attention list"
            )
        if question.origin == HarnessTurnOrigin.CHAT and question.chat_session_id:
            chat = await self._chat(project_id, question.chat_session_id)
            return question, chat.title, _chat_url(project_id, chat.id)
        if question.origin == HarnessTurnOrigin.MISSION and question.run_id:
            run = await self._run(project_id, question.run_id)
            return (
                question,
                str(run.metadata.get("name") or run.objective)[:300],
                _mission_url(project_id, run.id),
            )
        raise ValueError("question has no supported chat or mission owner")

    async def attention(self, project_id: str) -> dict[str, Any]:
        (await self._project(project_id))
        items: list[dict[str, Any]] = []
        approvals = await self.store.find_entities(
            Approval,
            {"status": ApprovalStatus.PENDING.value},
            engagement_id=project_id,
            newest_first=True,
            limit=_ATTENTION_LIMIT + 1,
        )
        deliveries = await self._unknown_deliveries(project_id)
        questions = await self.store.find_entities(
            HarnessInteraction,
            {"status": HarnessInteractionStatus.PENDING.value},
            engagement_id=project_id,
            newest_first=True,
            limit=_ATTENTION_LIMIT + 1,
        )
        for approval in approvals[:_ATTENTION_LIMIT]:
            try:
                _, title, url = await self._approval(project_id, approval.id)
            except (NotFoundError, ValueError):
                # diagnostic-expected: a pending item can become stale or leave this project between list and lookup.
                continue
            items.append(
                {
                    "kind": "approval",
                    "action_id": approval.id,
                    "owner_kind": approval.origin.value,
                    "owner_id": approval.chat_session_id
                    if approval.origin == ToolCallOrigin.CHAT
                    else approval.run_id,
                    "owner": title,
                    "url": url,
                    "summary": str(
                        approval.exact_request.get("tool_name") or "Tool request"
                    )[:200],
                    "risk": approval.risk_class.value,
                    "requested_at": approval.requested_at.isoformat(),
                }
            )
        for approval in deliveries[:_ATTENTION_LIMIT]:
            _, title, flagged_url = await self._reviewable_approval(
                project_id, approval.id
            )
            continuation = approval.continuation
            items.append(
                {
                    "kind": "unconfirmed_delivery",
                    "action_id": approval.id,
                    "owner_kind": approval.origin.value,
                    "owner_id": approval.chat_session_id
                    if approval.origin == ToolCallOrigin.CHAT
                    else approval.run_id,
                    "owner": title,
                    "url": flagged_url,
                    "summary": (
                        f"{approval.status.value} decision for "
                        + str(
                            approval.exact_request.get("tool_name") or "a tool request"
                        )[:200]
                        + ": its delivery outcome is unknown. Resolve it with "
                        "nebula.work.resolve_delivery after the operator checks."
                    ),
                    "risk": approval.risk_class.value,
                    "requested_at": (
                        continuation.updated_at
                        if continuation is not None
                        else approval.updated_at
                    ).isoformat(),
                }
            )
        for question in questions[:_ATTENTION_LIMIT]:
            try:
                _, title, url = await self._question(project_id, question.id)
            except (NotFoundError, ValueError):
                # diagnostic-expected: a pending item can become stale or leave this project between list and lookup.
                continue
            items.append(
                {
                    "kind": "question",
                    "action_id": question.id,
                    "owner_kind": question.origin.value,
                    "owner_id": question.chat_session_id
                    if question.origin == HarnessTurnOrigin.CHAT
                    else question.run_id,
                    "owner": title,
                    "url": url,
                    "summary": question.prompt[:500],
                    "contains_secret": question.contains_secret,
                    "requested_at": question.created_at.isoformat(),
                }
            )
        items.sort(
            key=lambda item: (item["requested_at"], item["action_id"]), reverse=True
        )
        return {
            "project_id": project_id,
            "items": items,
            "count": len(items),
            # Older items than these are waiting too.
            "more_items": any(
                len(rows) > _ATTENTION_LIMIT
                for rows in (approvals, deliveries, questions)
            ),
        }

    async def _unknown_deliveries(self, project_id: str) -> list[Approval]:
        """Decisions whose adapter delivery a dead worker left ``unknown``."""
        async with self.store.database.session() as database:
            return readable_entities(
                await database.scalars(
                    select(EntityRow)
                    .where(
                        EntityRow.engagement_id == project_id,
                        EntityRow.kind == Approval.entity_kind,
                        EntityRow.payload["continuation"]["adapter_status"].as_string()
                        == "unknown",
                    )
                    .order_by(EntityRow.updated_at.desc())
                    .limit(_ATTENTION_LIMIT + 1)
                ),
                Approval,
            )

    async def resolve_delivery(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Record the operator's outcome for one unknown adapter delivery."""
        approval, _, url = await self._reviewable_approval(
            project_id, arguments.get("action_id")
        )
        continuation = approval.continuation
        if continuation is None or continuation.adapter_status != "unknown":
            raise ValueError(
                "this approval has no unknown delivery to resolve; read it again"
            )
        if approval.revision != arguments.get("expected_revision"):
            raise ValueError(
                "approval changed; read its current revision before resolving"
            )
        resolution = arguments.get("resolution")
        if resolution not in {"delivered", "discarded"}:
            raise ValueError("choose delivered or discarded")
        reason = arguments.get("reason")
        if reason is not None:
            reason = _text(reason, "reason", 1000)
        await self._request(
            "POST",
            f"/api/v1/approvals/{quote(approval.id, safe='')}/adapter-delivery",
            {
                "expected_revision": approval.revision,
                "resolution": resolution,
                "reason": reason,
            },
        )
        saved = await self.store.get(Approval, approval.id)
        saved_status = saved.continuation.adapter_status if saved.continuation else None
        return {
            "action_id": saved.id,
            "revision": saved.revision,
            "delivery": saved_status,
            "resolved": saved_status in {"sent", "failed"},
            "url": url,
            "result": "outcome saved in Core; nothing was sent again. "
            + (
                "Start a new response to redo the work if it is still needed."
                if resolution == "discarded"
                else "The harness's own result shows whether the work finished."
            ),
        }

    async def approval_detail(self, project_id: str, action_id: Any) -> dict[str, Any]:
        approval, title, url = await self._reviewable_approval(project_id, action_id)
        exact = approval.exact_request
        return {
            "action_id": approval.id,
            "revision": approval.revision,
            "status": approval.status.value,
            "owner": title,
            "url": url,
            "tool_name": str(exact.get("tool_name") or "Tool request")[:200],
            "arguments": exact.get("arguments")
            if isinstance(exact.get("arguments"), dict)
            else {},
            "command": exact.get("argv")
            if isinstance(exact.get("argv"), list)
            else None,
            "target": approval.target,
            "risk": approval.risk_class.value,
            "expected_effects": approval.expected_effects,
            "policy_rationale": approval.policy_rationale,
            "requested_by": approval.requested_by,
            "expires_at": approval.expires_at.isoformat()
            if approval.expires_at
            else None,
            "delivery": {
                "status": approval.continuation.adapter_status,
                "detail": approval.continuation.adapter_detail,
                "needs_operator_outcome": approval.continuation.adapter_status
                == "unknown",
            }
            if approval.continuation is not None
            else None,
        }

    async def decide_approval(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        approval, _, url = await self._approval(project_id, arguments.get("action_id"))
        if approval.status != ApprovalStatus.PENDING:
            raise ValueError("approval is no longer pending; read it again")
        if approval.revision != arguments.get("expected_revision"):
            raise ValueError(
                "approval changed; read its current revision before deciding"
            )
        decision = arguments.get("decision")
        if decision not in {"approve", "reject", "stop"}:
            raise ValueError("choose approve, reject, or stop")
        reason = arguments.get("reason")
        if reason is not None:
            reason = _text(reason, "reason", 1000)
        await self._request(
            "POST",
            f"/api/v1/approvals/{quote(approval.id, safe='')}/decision",
            {"decision": decision, "reason": reason},
        )
        saved = await self.store.get(Approval, approval.id)
        return {
            "action_id": saved.id,
            "status": saved.status.value,
            "decision_recorded": saved.status.value
            in {"approved", "rejected", "cancelled"},
            "url": url,
            "result": "decision saved in Core; the chat or mission may still be running",
        }

    async def question_detail(self, project_id: str, action_id: Any) -> dict[str, Any]:
        question, title, url = await self._question(project_id, action_id)
        return {
            "action_id": question.id,
            "revision": question.revision,
            "status": question.status.value,
            "owner": title,
            "url": url,
            "prompt": question.prompt,
            "questions": question.questions,
            "response_schema": question.response_schema,
            "contains_secret": question.contains_secret,
        }

    async def answer_question(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        question, _, url = await self._question(project_id, arguments.get("action_id"))
        if question.status != HarnessInteractionStatus.PENDING:
            raise ValueError("question is no longer pending; read it again")
        if question.revision != arguments.get("expected_revision"):
            raise ValueError(
                "question changed; read its current revision before responding"
            )
        action = arguments.get("action")
        if action not in {"answer", "decline", "cancel"}:
            raise ValueError("choose answer, decline, or cancel")
        if question.contains_secret and action == "answer":
            raise ValueError(
                "this answer contains a secret; open the chat or mission to enter it privately"
            )
        response = arguments.get("response") or {}
        if not isinstance(response, dict) or (action == "answer" and not response):
            raise ValueError("provide the requested structured response")
        await self._request(
            "POST",
            f"/api/v1/harness-interactions/{quote(question.id, safe='')}/decision",
            {"action": action, "response": response},
        )
        saved = await self.store.get(HarnessInteraction, question.id)
        return {
            "action_id": saved.id,
            "status": saved.status.value,
            "response_recorded": saved.status != HarnessInteractionStatus.PENDING,
            "url": url,
            "result": "response delivered to the active harness turn; work may still be running",
        }

    async def update_chat(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._chat(project_id, arguments.get("session_id"))
        if session.revision != arguments.get("expected_revision"):
            raise ValueError("chat changed; read its current revision before updating")
        body: dict[str, Any] = {"expected_revision": session.revision}
        if "title" in arguments:
            body["title"] = _text(arguments["title"], "title", 300)
        if "archived" in arguments:
            if type(arguments["archived"]) is not bool:
                raise ValueError("archived must be true or false")
            body["archived"] = arguments["archived"]
        if "pinned" in arguments:
            if type(arguments["pinned"]) is not bool:
                raise ValueError("pinned must be true or false")
            body["pinned"] = arguments["pinned"]
        if "flag_color" in arguments:
            if arguments["flag_color"] not in (
                None,
                "red",
                "orange",
                "yellow",
                "green",
                "blue",
                "purple",
            ):
                raise ValueError("choose a listed flag color or null to clear it")
            body["flag_color"] = arguments["flag_color"]
        if len(body) == 1:
            raise ValueError("provide a title, archived state, pin, or flag color")
        await self._request(
            "PATCH", f"/api/v1/chat-sessions/{quote(session.id, safe='')}", body
        )
        saved = await self._chat(project_id, session.id)
        return {
            "session_id": saved.id,
            "title": saved.title,
            "archived": isinstance(saved.metadata.get("archived_at"), str),
            "pinned": saved.metadata.get("pinned") is True,
            "flag_color": saved.metadata.get("flag_color"),
            "revision": saved.revision,
            "url": _chat_url(project_id, saved.id),
        }

    async def set_priority(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        priority = arguments.get("priority")
        if priority not in ("high", "normal"):
            raise ValueError("priority must be high or normal")
        if arguments.get("session_id"):
            session = await self._chat(project_id, arguments["session_id"])
            await self._request(
                "PATCH",
                f"/api/v1/chat-sessions/{quote(session.id, safe='')}",
                {"priority": priority},
            )
            saved = await self._chat(project_id, session.id)
            return {
                "session_id": saved.id,
                "priority": "high" if marked_high(saved.metadata) else "normal",
                "url": _chat_url(project_id, saved.id),
                "result": "saved; waiting work from this chat and its subagents is now taken first",
            }
        await self._request(
            "PUT",
            f"/api/v1/engagements/{quote(project_id, safe='')}/priority",
            {"priority": priority},
        )
        project = await self.store.get(Engagement, project_id)
        return {
            "project_id": project_id,
            "priority": "high" if marked_high(project.metadata) else "normal",
            "result": "saved; waiting work from every chat in this project is now taken first",
        }

    async def rewind_chat(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        revision = arguments.get("expected_revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("read the chat and pass its current revision")
        if session.revision != revision:
            raise ValueError("chat changed; read its current revision before rewinding")
        message_id = _text(arguments.get("before_message_id"), "before_message_id", 200)
        try:
            target = await self.store.get(ChatMessage, message_id)
        except NotFoundError as exc:
            raise ValueError("choose an active user message from this chat") from exc
        if (
            target.session_id != session.id
            or target.role != ChatRole.USER
            or message_is_replaced(target)
        ):
            raise ValueError("choose an active user message from this chat")
        result = await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(session.id, safe='')}/rewind",
            {"before_message_id": message_id, "expected_revision": revision},
        )
        saved = await self._messageable_chat(project_id, session.id)
        retracted = await self.store.get(ChatMessage, message_id)
        if not message_is_replaced(retracted):
            raise RuntimeError("Core did not save the requested message retraction")
        return {
            "session_id": saved.id,
            "revision": saved.revision,
            "url": _chat_url(project_id, saved.id),
            "retracted_from_message_id": message_id,
            "active_message_count": len(result["messages"]),
            "retracted_message_count": len(result["replaced"]),
            "result": "history retracted in Core; sending replacement text is a separate action",
        }

    async def fork_chat(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        source = await self._chat(project_id, arguments.get("session_id"))
        if source.revision != arguments.get("expected_revision"):
            raise ValueError("chat changed; read its current revision before forking")
        message_id = _text(
            arguments.get("through_message_id"), "through_message_id", 200
        )
        if not any(
            item.id == message_id
            for item in (await self.chat.session_messages(source.id))
        ):
            raise ValueError("choose a message ID from this chat's saved transcript")
        title = arguments.get("title")
        created = await self._request(
            "POST",
            f"/api/v1/chat/sessions/{quote(source.id, safe='')}/fork",
            {
                "through_message_id": message_id,
                "butler_initiated": True,
                **({"title": _text(title, "title", 300)} if title is not None else {}),
            },
        )
        fork = await self._chat(project_id, created["id"])
        return {
            "session_id": fork.id,
            "parent_session_id": source.id,
            "forked_from_message_id": message_id,
            "title": fork.title,
            "revision": fork.revision,
            "url": _chat_url(project_id, fork.id),
        }

    async def delete_chat(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._chat(project_id, arguments.get("session_id"))
        if session.revision != arguments.get("expected_revision"):
            raise ValueError("chat changed; read its current revision before deleting")
        if session.title != arguments.get("confirm_title"):
            raise ValueError("chat title changed; read the exact chat before deleting")
        await self._request(
            "DELETE",
            f"/api/v1/chat-sessions/{quote(session.id, safe='')}",
            {},
            headers={"If-Match": str(session.revision)},
        )
        return {
            "session_id": session.id,
            "title": session.title,
            "deleted": True,
            "result": "chat deleted from Core",
        }

    async def retry_chat_turn(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        turn = await self.store.get(
            HarnessTurn, _text(arguments.get("turn_id"), "turn_id", 200)
        )
        if (
            turn.engagement_id != project_id
            or turn.chat_session_id != session.id
            or turn.origin != HarnessTurnOrigin.CHAT
        ):
            raise ValueError("choose a harness turn from this project chat")
        if turn.revision != arguments.get("expected_revision"):
            raise ValueError("chat turn changed; read the chat before retrying")
        if turn.status not in {
            HarnessTurnStatus.FAILED,
            HarnessTurnStatus.CANCELLED,
            HarnessTurnStatus.INTERRUPTED,
        }:
            raise ValueError(
                "only failed, cancelled, or interrupted chat turns can be retried"
            )
        existing = await self.store.find_entities(
            HarnessTurn,
            {"metadata.retry_of_turn_id": turn.id},
            engagement_id=project_id,
            newest_first=True,
            limit=1,
        )
        if existing:
            replacement = existing[0]
            result = "an existing linked retry is already saved in Core"
        else:
            created = await self._request(
                "POST",
                f"/api/v1/harness-turns/{quote(turn.id, safe='')}/retry",
                {},
            )
            replacement = await self.store.get(HarnessTurn, created["id"])
            result = "linked retry started in Core; work may still be running"
        return {
            "session_id": session.id,
            "turn_id": replacement.id,
            "retry_of_turn_id": turn.id,
            "status": replacement.status.value,
            "url": _chat_url(project_id, session.id),
            "result": result,
        }

    async def retry_mission(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        run = await self._run(project_id, arguments.get("run_id"))
        if run.revision != arguments.get("expected_revision"):
            raise ValueError(
                "mission changed; read its current revision before retrying"
            )
        if run.status not in {
            RunStatus.COMPLETE,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.INTERRUPTED,
        }:
            raise ValueError(
                "only a completed, failed, cancelled, or interrupted mission can be retried"
            )
        allow_cloud = arguments.get("allow_cloud_tool_results", False)
        if type(allow_cloud) is not bool:
            raise ValueError("allow_cloud_tool_results must be true or false")
        existing = next(
            iter(
                await self.store.find_entities(
                    AgentRun,
                    {"metadata.retry_of_run_id": run.id},
                    engagement_id=project_id,
                    newest_first=True,
                    limit=1,
                )
            ),
            None,
        )
        if existing is not None:
            return {
                "run_id": existing.id,
                "retry_of_run_id": run.id,
                "status": existing.status.value,
                "url": _mission_url(project_id, existing.id),
                "result": "an existing retry is already saved in Core",
            }
        created = await self._request(
            "POST",
            f"/api/v1/runs/{quote(run.id, safe='')}/retry",
            {"allow_cloud_tool_results": allow_cloud},
        )
        saved = await self._run(project_id, created["id"])
        return {
            "run_id": saved.id,
            "retry_of_run_id": run.id,
            "status": saved.status.value,
            "url": _mission_url(project_id, saved.id),
            "result": "retry started in Core; work may still be running",
        }

    async def _runtime(self, arguments: dict[str, Any]) -> tuple[str, str, str]:
        requested_backend = arguments.get("backend")
        requested_profile = arguments.get("profile_id")
        requested_model = arguments.get("model")
        if requested_backend is not None and requested_backend not in {
            "provider",
            "harness",
        }:
            raise ValueError("choose provider or harness backend")
        if requested_profile is not None:
            profile_id = _text(requested_profile, "profile_id", 200)
            if requested_backend is None:
                raise ValueError("provide backend with profile_id")
            backend = requested_backend
        else:
            available = await model_choices(self.store)
            backend = requested_backend or (
                "provider" if available["providers"] else "harness"
            )
            options = available["providers" if backend == "provider" else "harnesses"]
            if not options:
                raise ValueError(
                    f"no enabled {backend} runtime is configured; choose one in Settings"
                )
            profile_id = options[0]["id"]
        if backend == "provider":
            provider_profile = await self.store.get(ProviderProfile, profile_id)
            choices = provider_profile.model_allowlist
            default = provider_profile.metadata.get("default_model")
            enabled = routable(provider_profile)
        else:
            harness_profile = await self.store.get(HarnessProfile, profile_id)
            choices = harness_profile.capabilities.models
            default = harness_profile.default_model
            enabled = routable(harness_profile)
        model = (
            requested_model
            or (default if default in choices else None)
            or (choices[0] if choices else None)
        )
        if not enabled or not isinstance(model, str) or model not in choices:
            raise ValueError(
                "choose an enabled runtime and one of its listed models from nebula.work.catalog"
            )
        return backend, profile_id, model

    async def start_chat(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        (await self._project(project_id))
        prompt = _text(arguments.get("prompt"), "prompt", 20000)
        backend, profile_id, model = await self._runtime(arguments)
        setting_values = arguments.get("settings") or {}
        if not isinstance(setting_values, dict):
            raise ValueError("settings must contain Assistant settings choices")
        if {"backend", "profile_id", "model"} & setting_values.keys():
            raise ValueError(
                "choose the new chat runtime with backend, profile_id, and model"
            )
        settings = (
            ChatAssistantConfigPatch.model_validate(setting_values)
            if setting_values
            else None
        )
        tools_enabled = setting_values.get(
            "tools_enabled", arguments.get("tools_enabled", False)
        )
        if type(tools_enabled) is not bool:
            raise ValueError("tools_enabled must be true or false")
        harness_session_id = arguments.get("harness_session_id")
        if harness_session_id is not None:
            harness_session_id = _text(harness_session_id, "harness_session_id", 200)
            if backend != "harness":
                raise ValueError("only harness chats can resume an existing session")
        chosen = (
            settings.model_dump(exclude_unset=True, mode="json") if settings else {}
        )
        if backend == "provider":
            request = ChatCompletionRequest(
                backend=ChatBackend.PROVIDER,
                butler_initiated=True,
                engagement_id=project_id,
                provider_id=profile_id,
                model=model,
                messages=[ChatRequestMessage(role=ChatRole.USER, content=prompt)],
                tools_enabled=tools_enabled,
                planning_enabled=chosen.get("planning_enabled", False),
                mcp_server_ids=chosen.get("mcp_server_ids", []),
                mcp_context_mode=chosen.get("mcp_context_mode", "on_demand"),
                hook_ids=chosen.get("hook_ids", []),
                include_knowledge=chosen.get("include_knowledge", True),
                allow_cloud_knowledge=chosen.get("allow_cloud_knowledge", False),
                allow_subagents=chosen.get("allow_subagents", False),
                allow_agent_messaging=chosen.get("allow_agent_messaging", False),
                max_active_subagents=chosen.get("max_active_subagents"),
                subagent_reasoning_effort=chosen.get("subagent_reasoning_effort"),
                reasoning_effort=chosen.get("reasoning_effort"),
                stream=True,
            )
            prepared = await self.chat.prepare_async(request)
            if prepared.turn is None:
                raise RuntimeError("Core did not prepare a durable chat turn")
            (await self.chat.start_provider_turn(prepared))
            session = prepared.session or prepared.pending_session
            if session is None:
                raise RuntimeError("Core did not save the assistant chat")
            turn_id = prepared.turn.id
        else:
            session, turn, harness_turn = await self.harness.prepare_chat(
                engagement_id=project_id,
                butler_initiated=True,
                profile_id=profile_id,
                model=model,
                prompt=prompt,
                chat_session_id=None,
                harness_session_id=harness_session_id,
                mcp_server_ids=chosen.get("mcp_server_ids", []),
                include_knowledge=chosen.get("include_knowledge", True),
                allow_cloud_knowledge=chosen.get("allow_cloud_knowledge", False),
                allow_remote_mcp=False,
                allow_agent_messaging=chosen.get("allow_agent_messaging", False),
                harness_mode=chosen.get("harness_mode"),
                planning_enabled=chosen.get("planning_enabled", False),
                harness_reasoning_effort=chosen.get("harness_reasoning_effort"),
                harness_service_tier=chosen.get("harness_service_tier"),
                harness_cyber_access_program=chosen.get("harness_cyber_access_program"),
                provider_subagent={
                    **(
                        {"harness_profile_id": chosen["subagent_harness_profile_id"]}
                        if chosen.get("subagent_harness_profile_id")
                        else {
                            "provider_profile_id": chosen.get(
                                "subagent_provider_id", ""
                            )
                        }
                    ),
                    "model": chosen.get("subagent_model", ""),
                    **(
                        {"max_active": chosen["max_active_subagents"]}
                        if chosen.get("max_active_subagents")
                        else {}
                    ),
                    **(
                        {"reasoning_effort": chosen["subagent_reasoning_effort"]}
                        if chosen.get("subagent_reasoning_effort")
                        else {}
                    ),
                }
                if chosen.get("allow_subagents")
                else None,
            )
            (await self.harness.start_chat_turn(harness_turn.id))
            turn_id = turn.id
        saved = await self._chat(project_id, session.id)
        return {
            "session_id": saved.id,
            "title": saved.title,
            "url": _chat_url(project_id, saved.id),
            "turn_id": turn_id,
            "backend": saved.backend.value,
            "status": "queued",
            "result": "chat is saved; Core starts it when runtime and host capacity are available",
        }

    async def message_chat(
        self,
        project_id: str,
        arguments: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        text = _text(arguments.get("text"), "text", 20000)
        delivery = arguments.get("delivery", "next")
        if delivery in {"steer", "immediate"}:
            pending = await self.chat.pending_turn(session.id)
            if (
                pending is not None
                and session.backend == ChatBackend.HARNESS
                and pending.harness_turn_id
            ):
                active_turn = await self.store.get(HarnessTurn, pending.harness_turn_id)
                active_session = await self.store.get(
                    HarnessSession, active_turn.harness_session_id
                )
                active_profile = await self.store.get(
                    HarnessProfile, active_session.harness_profile_id
                )
                if active_profile.kind == HarnessKind.GROK_ACP:
                    # Grok ACP cannot steer, including while its turn is still
                    # routing. Keep immediate guidance out of the follow-up
                    # queue so it cannot arrive after the research state changes.
                    return {
                        "session_id": session.id,
                        "delivery": "held",
                        "reason": "active_turn_cannot_steer",
                        "turn_id": pending.id,
                    }
                if delivery == "immediate":
                    await self.harness.steer_turn(
                        pending.harness_turn_id,
                        text,
                        actor_id="control-assistant",
                        title="Butler guidance",
                    )
                else:
                    await self.harness.steer_turn(
                        pending.harness_turn_id, text, actor_id="control-assistant"
                    )
                return {
                    "session_id": session.id,
                    "delivery": "steered",
                    "turn_id": pending.id,
                }
            if delivery == "steer":
                raise ValueError(
                    "live steering requires an active harness chat; use delivery=next to queue a follow-up"
                )
            if pending is not None:
                return {
                    "session_id": session.id,
                    "delivery": "held",
                    "reason": "active_turn_cannot_steer",
                }
        if delivery not in {"next", "immediate"}:
            raise ValueError("choose next, steer, or immediate delivery")
        settings = await chat_request_settings(self.store, session)
        request = ChatCompletionRequest(
            engagement_id=project_id,
            session_id=session.id,
            messages=[ChatRequestMessage(role=ChatRole.USER, content=text)],
            stream=True,
            **settings,
        )
        if delivery == "immediate":
            # This path deliberately bypasses the follow-up queue. Paused legacy
            # queue entries stay visible for the operator to review.
            if request.backend == ChatBackend.PROVIDER:
                prepared = await self.chat.prepare_async(request)
                if prepared.turn is None:
                    raise RuntimeError("Core did not prepare a durable chat turn")
                (await self.chat.start_provider_turn(prepared))
                return {
                    "session_id": session.id,
                    "delivery": "started",
                    "turn_id": prepared.turn.id,
                }
            _, turn, harness_turn = await self.harness.prepare_chat(
                engagement_id=project_id,
                profile_id=request.harness_profile_id,
                model=request.model,
                prompt=text,
                chat_session_id=session.id,
                harness_session_id=session.harness_session_id,
                mcp_server_ids=request.mcp_server_ids,
                include_knowledge=request.include_knowledge,
                allow_cloud_knowledge=request.allow_cloud_knowledge,
                allow_remote_mcp=request.allow_cloud_tool_results,
                allow_agent_messaging=request.allow_agent_messaging,
                harness_mode=request.harness_mode,
                planning_enabled=request.planning_enabled,
                harness_reasoning_effort=request.harness_reasoning_effort,
                harness_service_tier=request.harness_service_tier,
                harness_cyber_access_program=request.harness_cyber_access_program,
                provider_subagent=request.harness_provider_subagent(),
                pending_provider_subagent=request.harness_pending_provider_subagent(),
            )
            (await self.harness.start_chat_turn(harness_turn.id))
            return {"session_id": session.id, "delivery": "started", "turn_id": turn.id}
        queue = await self.queue.get(session.id)
        # Proactive Butler actions reuse a stable private key on recovery. The
        # ordinary operator-facing capability still gets a fresh key per call.
        key = (
            _text(idempotency_key, "idempotency_key", 200)
            if idempotency_key is not None
            else f"control:{uuid4()}"
        )
        saved = await self.queue.write(
            session.id,
            QueueWrite(
                expected_revision=queue.revision
                if (await self.queue.exists(session.id))
                else 0,
                action="enqueue",
                idempotency_key=key,
                request=request,
            ),
            follows_chat_settings=True,
        )
        item = next(item for item in saved.items if item.get("key") == key)
        return {
            "session_id": session.id,
            "url": _chat_url(project_id, session.id),
            "delivery": "queued",
            "item_id": item["id"],
            "status": item["status"],
        }

    async def _saved_chat_reply(
        self,
        project_id: str,
        session_id: str,
        turn_id: str | None,
        harness_turn_id: str | None,
    ) -> str | None:
        for field, value in (
            ("metadata.chat_turn_id", turn_id),
            ("metadata.harness_turn_id", harness_turn_id),
        ):
            if not isinstance(value, str):
                continue
            messages = await self.store.find_entities(
                ChatMessage,
                {"role": ChatRole.ASSISTANT.value, field: value, "metadata.kind": None},
                engagement_id=project_id,
                session_id=session_id,
                newest_first=True,
                limit=1,
            )
            if messages:
                return messages[0].content[:4000]
        return None

    async def await_chat_result(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Wait briefly for one queued or immediately delivered chat reply."""

        session = await self._messageable_chat(project_id, arguments.get("session_id"))
        item_id = arguments.get("item_id")
        turn_id = arguments.get("turn_id")
        if (item_id is None) == (turn_id is None):
            raise ValueError("provide exactly one item_id or turn_id")
        if item_id is not None:
            item_id = _text(item_id, "item_id", 200)
        if turn_id is not None:
            turn_id = _text(turn_id, "turn_id", 200)
        timeout = arguments.get("timeout_seconds", 20)
        if type(timeout) is not int or not 0 <= timeout <= 25:
            raise ValueError("timeout_seconds must be between 0 and 25")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if turn_id is not None:
                turn = await self.store.get(ChatTurn, turn_id)
                if turn.engagement_id != project_id or turn.session_id != session.id:
                    raise ValueError("turn does not belong to this project chat")
                status = turn.status.value
                result = {
                    "session_id": session.id,
                    "turn_id": turn.id,
                    "harness_turn_id": turn.harness_turn_id,
                    "turn_status": status,
                    "url": _chat_url(project_id, session.id),
                }
                if status in {
                    "complete",
                    "failed",
                    "cancelled",
                    "interrupted",
                    "waiting_approval",
                }:
                    saved_reply = await self._saved_chat_reply(
                        project_id, session.id, turn.id, turn.harness_turn_id
                    )
                    if saved_reply is not None:
                        result["saved_reply"] = saved_reply
                    result["result"] = (
                        "saved reply available"
                        if status == "complete" and saved_reply is not None
                        else "turn needs approval in the chat"
                        if status == "waiting_approval"
                        else "turn needs review in the chat"
                        if status in {"failed", "cancelled", "interrupted"}
                        else "no saved reply for this turn; inspect the chat"
                    )
                    return result
                if loop.time() >= deadline:
                    return {**result, "result": "still in progress"}
                await asyncio.sleep(min(0.5, max(0.0, deadline - loop.time())))
                continue
            queue = await self.queue.get(session.id)
            item = next((row for row in queue.items if row.get("id") == item_id), None)
            if item is None:
                raise ValueError(
                    "follow-up is no longer in the recent queue; read the chat before reporting its outcome"
                )
            status = str(item.get("status") or "unknown")
            result = {
                "session_id": session.id,
                "item_id": item_id,
                "queue_status": status,
                "turn_id": item.get("turn_id"),
                "harness_turn_id": item.get("harness_turn_id"),
                "detail": item.get("detail"),
                "url": _chat_url(project_id, session.id),
            }
            if status in {
                "complete",
                "cancelled",
                "needs_review",
                "failed",
                "interrupted",
            }:
                turn_id = item.get("turn_id")
                harness_turn_id = item.get("harness_turn_id")
                if isinstance(turn_id, str) or isinstance(harness_turn_id, str):
                    saved_reply = await self._saved_chat_reply(
                        project_id, session.id, turn_id, harness_turn_id
                    )
                    if saved_reply is not None:
                        result["saved_reply"] = saved_reply
                result["result"] = (
                    "saved reply available"
                    if result.get("saved_reply") and status == "complete"
                    else "follow-up needs review in the chat"
                    if status in {"needs_review", "failed", "interrupted", "cancelled"}
                    else "no saved reply for this follow-up; inspect the chat"
                )
                return result
            if queue.paused or loop.time() >= deadline:
                return {
                    **result,
                    "result": "queue paused" if queue.paused else "still in progress",
                }
            await asyncio.sleep(min(0.5, max(0.0, deadline - loop.time())))

    async def stop_chat(self, project_id: str, session_id: Any) -> dict[str, Any]:
        session = await self._non_subagent_chat(project_id, session_id)
        pending = await self.chat.pending_turn(session.id)
        if pending is None:
            return {"session_id": session.id, "status": "idle", "stopped": False}
        if pending.harness_turn_id:
            await self.harness.cancel_turn(
                pending.harness_turn_id, reason="Stopped through Butler"
            )
        else:
            await self.chat.stop_provider_turn(pending.id)
        observed = await self.chat.pending_turn(session.id)
        return {
            "session_id": session.id,
            "turn_id": pending.id,
            "stop_requested": True,
            "stopped": observed is None,
            "status": observed.status.value if observed else "idle",
        }

    def _holds_path(self, project_id: str) -> str:
        return f"/api/v1/engagements/{quote(project_id, safe='')}"

    async def holds(self, project_id: str) -> dict[str, Any]:
        view = await self._request("GET", f"{self._holds_path(project_id)}/hold", {})
        return _hold_summary(project_id, view)

    async def hold_chats(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        session_ids = arguments.get("session_ids") or []
        all_active = arguments.get("all_active") is True
        if not all_active and not session_ids:
            raise ValueError("pass session_ids, or all_active=true for every busy chat")
        for session_id in session_ids:
            await self._chat(project_id, session_id)
        view = await self._request(
            "POST",
            f"{self._holds_path(project_id)}/holds",
            {
                "session_ids": session_ids,
                "all_active": all_active,
                "reason": _text(
                    arguments.get("reason") or "Priorities changed", "reason", 500
                ),
            },
        )
        return {
            "batch_id": view.get("batch_id"),
            "held_chats": [hold["session_id"] for hold in view.get("holds", [])],
            **_hold_summary(project_id, view),
            "result": "held; running steps get a short grace period, then stop. New chats and goals in this project still start.",
        }

    async def release_chats(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if not arguments.get("batch_id") and not arguments.get("session_ids"):
            raise ValueError("pass the batch_id or session_ids to release")
        view = await self._request(
            "POST",
            f"{self._holds_path(project_id)}/holds/release",
            {
                key: arguments[key]
                for key in ("batch_id", "session_ids", "reason")
                if arguments.get(key)
            },
        )
        released = view.get("released", [])
        return {
            "released_chats": [hold["session_id"] for hold in released],
            "restored_goals": [
                item for hold in released for item in hold.get("restored_goals", [])
            ],
            **_hold_summary(project_id, view),
        }

    async def hold_project(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        view = await self._request(
            "POST",
            f"{self._holds_path(project_id)}/hold",
            {
                "reason": _text(
                    arguments.get("reason") or "Held through Butler", "reason", 500
                )
            },
        )
        return _hold_summary(project_id, view)

    async def release_project(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        current = await self._request("GET", f"{self._holds_path(project_id)}/hold", {})
        hold = current.get("hold") or {}
        if not current.get("held") or not hold.get("id"):
            return {**_hold_summary(project_id, current), "released": False}
        view = await self._request(
            "POST",
            f"{self._holds_path(project_id)}/hold/{quote(hold['id'], safe='')}/release",
            {"reason": arguments.get("reason") or "Released through Butler"},
        )
        return {**_hold_summary(project_id, view), "released": True}

    async def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://127.0.0.1",
            timeout=30.0,
        ) as client:
            response = await client.request(
                method,
                path,
                json=body,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    **(headers or {}),
                },
            )
        if response.is_error:
            detail = response.text or response.reason_phrase
            refused = goal_precondition_refusal(response)
            if refused is not None:
                raise refused

            class WorkActionFailure(ValueError):
                # Core's own caller reads this; the text stays as it was.
                core_status_code = response.status_code

            if response.headers.get("X-Nebula-Model-Safe") == "1":
                raise WorkActionFailure(
                    f"Core rejected the work action ({response.status_code}): "
                    f"{_error_detail(response, '')[:500]}"
                )

            class OpaqueWorkActionFailure(WorkActionFailure):
                _nebula_opaque = True

            raise OpaqueWorkActionFailure(
                f"Core rejected the work action ({response.status_code}): {detail[:500]}"
            )
        return response.json() if response.content else {}

    async def start_mission(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        (await self._project(project_id))
        name = _text(arguments.get("name"), "name", 300)
        objective = _text(arguments.get("objective"), "objective", 10000)
        backend, profile_id, model = await self._runtime(arguments)
        max_tool_calls = arguments.get("max_tool_calls")
        if max_tool_calls is not None and (
            type(max_tool_calls) is not int or not 0 <= max_tool_calls <= 100
        ):
            raise ValueError("max_tool_calls must be from 0 to 100")
        autonomy = None
        if "browser_autonomy" in arguments:
            raw_autonomy = arguments["browser_autonomy"]
            if not isinstance(raw_autonomy, dict):
                raise ValueError("browser_autonomy must name a session and targets")
            required_lease = START_MISSION_SCHEMA["properties"]["browser_autonomy"][
                "required"
            ]
            missing_lease = [
                field for field in required_lease if field not in raw_autonomy
            ]
            if missing_lease:
                raise ValueError(
                    "browser_autonomy requires explicit " + ", ".join(missing_lease)
                )
            risk_classes = raw_autonomy["allowed_risk_classes"]
            offered_risks = START_MISSION_SCHEMA["properties"]["browser_autonomy"][
                "properties"
            ]["allowed_risk_classes"]["items"]["enum"]
            if not isinstance(risk_classes, list) or not risk_classes:
                raise ValueError("browser_autonomy requires explicit risk classes")
            if any(risk not in offered_risks for risk in risk_classes):
                raise ValueError(
                    "browser_autonomy contains an unsupported browser risk class; "
                    "open Browser for operator-controlled testing"
                )
            if raw_autonomy.get("credential_refs"):
                raise ValueError(
                    "browser credential grants belong in the operator-controlled Browser"
                )
            autonomy = BrowserAutonomyRequestModel.model_validate(raw_autonomy)
            session = await self.store.get(BrowserSession, autonomy.session_id)
            if session.engagement_id != project_id:
                raise ValueError("browser session is outside the selected project")
        body: dict[str, Any] = {
            "engagement_id": project_id,
            "name": name,
            "objective": objective,
            "backend": RunBackend.NATIVE.value
            if backend == "provider"
            else RunBackend.HARNESS.value,
            "provider_id": profile_id if backend == "provider" else None,
            "harness_profile_id": profile_id if backend == "harness" else None,
            "model": model,
            "allow_cloud_tool_results": False,
        }
        if max_tool_calls is not None:
            body["max_tool_calls"] = max_tool_calls
        if autonomy is not None:
            body["browser_autonomy"] = autonomy.model_dump(mode="json")
        result = await self._request("POST", "/api/v1/missions", body)
        run = await self._run(project_id, result["id"])
        saved_autonomy = run.metadata.get("browser_autonomy")
        if autonomy is not None and saved_autonomy != autonomy.model_dump(mode="json"):
            raise ValueError(
                "mission was saved without the requested browser lease; inspect Core before retrying"
            )
        return {
            "run_id": run.id,
            "url": _mission_url(project_id, run.id),
            "name": str(run.metadata.get("name") or name),
            "status": run.status.value,
            "browser_session_id": autonomy.session_id if autonomy is not None else None,
            "result": "mission is saved in Core",
        }

    async def steer_mission(
        self, project_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        run = await self._run(project_id, arguments.get("run_id"))
        text = _text(arguments.get("text"), "text", 20000)
        if run.backend != RunBackend.HARNESS:
            raise ValueError(
                "live mission steering is available for active harness missions only; inspect this mission to discuss or stop it"
            )
        await self._request("POST", f"/api/v1/runs/{run.id}/steer", {"text": text})
        observed = await self._run(project_id, run.id)
        return {"run_id": run.id, "status": observed.status.value, "steered": True}

    async def stop_mission(self, project_id: str, run_id: Any) -> dict[str, Any]:
        run = await self._run(project_id, run_id)
        await self._request(
            "POST",
            f"/api/v1/runs/{run.id}/stop",
            {"reason": "Stopped through Butler"},
        )
        observed = await self._run(project_id, run.id)
        return {
            "run_id": run.id,
            "status": observed.status.value,
            "stopped": observed.status.value in {"cancelled", "complete"},
        }


_ALL_WORK_TOOLS: tuple[tuple[str, str, dict[str, Any], bool], ...] = (
    (
        "nebula.work.catalog",
        "List project controls and runtimes, including chat settings, MCP capability selection, follow-up delivery, and result checks; pass operation for one exact action schema.",
        CATALOG_SCHEMA,
        True,
    ),
    (
        "nebula.work.host_load",
        "Read current Core CPU capacity and pressure, available-memory ratio, busy/deferred reason, measurement availability and sample age from /api/v1/host-load. Each invocation makes a fresh authenticated Core request; Core shares a bounded one-second sampler cache. Read this before diagnosing queued chats or missions; queued means saved, not running, and missing measurements remain unknown.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.host_pressure",
        "Read saved/effective host pressure thresholds, current CPU use, memory use, runnable tasks/capacity and Core-cgroup I/O PSI some avg10, wait reason and effective provider/background concurrency. Change thresholds through nebula.settings.api_request PUT /api/v1/host-pressure with current host_id, expected_revision and thresholds {cpu,memory,load,io} ratios (0,1]. Defaults are 0.8. Changes apply live to new starts; active work continues. Host load and host I/O PSI are telemetry only; Core I/O PSI is stalled task time, not disk utilization. Read back after saving.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.host_cpu_budget",
        "Read this Core host's CPU budget, saved enabled state, host identity/revision, worker count, Linux affinity and actual executor_state. Settings → Setup enables background PDF workers shared across projects. Change through Settings GET/PUT /api/v1/host-cpu-budget with fresh host_id/expected_revision, cpu_limit and enabled only for an explicit activation/disable request; omitting enabled preserves state. Poll fresh reads while pending: running requires executor_state=running and apply_state=applied; disabled requires zero workers. Resize/disable drains accepted PDF work. External chat/tool/LLM/GPU processes are outside this pool.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.overview",
        "List this project's main chats, delegated subagents, and missions with current status and IDs. Call before choosing a target.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.chats",
        "Page this project's saved main conversations, including blocked, idle, archived, pinned, and flagged chats. To find chats by name, pass query with title words (any word matches, so several names fit in one call). Use next_offset to continue past the first page before concluding a named chat is absent.",
        CHATS_PAGE_SCHEMA,
        True,
    ),
    (
        "nebula.work.work_items",
        "Page saved Work board items in the selected project. Use next_offset to find older tasks. Read an exact item before changing it.",
        PAGE_SCHEMA,
        True,
    ),
    (
        "nebula.work.work_item",
        "Read one selected-project Work item, its revision, assignment, status, priority and description. Use next_description_offset to read a long description fully.",
        WORK_ITEM_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.work_setting",
        "Read whether agents may use this project's built-in Work tools and the current project revision before changing access.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.set_work_setting",
        "Enable or disable this project's built-in agent Work tools after explicit operator instruction. Read the setting first and pass its current project revision. Existing Work records remain visible.",
        WORK_SETTING_SCHEMA,
        False,
    ),
    (
        "nebula.work.work_stages",
        "Read this project's Work schema: ordered stages (key, label, entry criteria, flag when empty), item kinds (parent kind, stage range) and outcomes (final or not), with the current project revision. A subproject without its own stages uses its nearest parent's schema: effective_stages, effective_kinds, effective_outcomes and inherited_from report it. project_stage is derived by Core from the most advanced open item and cannot be set. stage_summaries contains Butler’s saved notes.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.set_work_stages",
        "Replace this project's Work schema after explicit operator instruction. Read it first, pass the full stage list and the current project revision; pass kinds or outcomes only to replace those lists. Items keep their keys; an item whose stage is no longer listed shows under Other stage.",
        WORK_STAGES_SCHEMA,
        False,
    ),
    (
        "nebula.work.set_stage_summaries",
        "Write Butler’s short Project Snapshot summaries. Read work_stages for effective stage keys and the current revision. Synthesize what each stage is doing from observed work, name the concrete tool or deliverable and its purpose, and cover missing or changed stages. Submit one sentence per stage key (up to 240 characters). Omitted summaries stay saved. Use check-ins as evidence.",
        BUTLER_STAGE_SUMMARIES_SCHEMA,
        False,
    ),
    (
        "nebula.work.work_updates",
        "Page saved check-ins for one selected-project Work item, including older updates. Use next_offset until the desired update is found, then read its exact text.",
        WORK_UPDATES_SCHEMA,
        True,
    ),
    (
        "nebula.work.work_update",
        "Read one saved Work check-in's exact summary, next step, or blocker. Use next_content_offset to retrieve a long field fully.",
        WORK_UPDATE_SCHEMA,
        True,
    ),
    (
        "nebula.work.create_work_item",
        "Create a manual Work item in this project after explicit operator instruction. Use a stable request_id for retry; a saved item and its Work board URL are returned.",
        WORK_ITEM_CREATE_SCHEMA,
        False,
    ),
    (
        "nebula.work.update_work_item",
        "Change the title, description, priority, assignment, stage, kind, parent or outcome of one Work item after explicit operator instruction. Read it first and pass its current revision; use assignee_session_id=null to unassign. A final outcome needs outcome_reason and closes the item at its stage; outcome=null reopens it. A parent cannot close while a child is open.",
        WORK_ITEM_UPDATE_SCHEMA,
        False,
    ),
    (
        "nebula.work.check_in_work_item",
        "Post a progress update and optionally change status, stage or outcome on one Work item after explicit operator instruction. Read it first, pass its revision and a stable request_id, then verify the saved status. A blocker sets status to blocked. A final outcome needs outcome_reason and closes the item at its stage; reopen=true clears it.",
        WORK_ITEM_CHECK_IN_SCHEMA,
        False,
    ),
    (
        "nebula.work.harness_quota",
        "Read one enabled harness's vendor-reported included quota windows and separate credit balances by profile ID from the runtime catalog. Grok and Codex credits may remain usable after included usage is exhausted; unavailable is unknown, not zero. Set refresh true for a new vendor read.",
        HARNESS_QUOTA_SCHEMA,
        True,
    ),
    (
        "nebula.work.chat",
        "Read recent messages and pending activity for one listed assistant chat. After a follow-up, inspect this and the queue before reporting what the agent achieved.",
        CHAT_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.chat_messages",
        "Page active user and assistant message previews in one listed main chat. Use next_before_message_id to find an older exact user message before a rewind; retracted messages are omitted.",
        CHAT_MESSAGES_SCHEMA,
        True,
    ),
    (
        "nebula.work.timeline",
        "Read a named Assistant and its delegated agents over the last hours from saved Core evidence. Accept session_id from overview or agent title; ambiguous names return choices. Page with next_cursor until has_more is false before a thorough brief. Report observed actions, repeated attempts, blockers, evidence and next steps; treat agent reports as claims and quiet gaps as unknown, not proof of wasted time.",
        TIMELINE_SCHEMA,
        True,
    ),
    (
        "nebula.work.goals",
        "List Core-owned conversation goals and separately labelled read-only native harness goal snapshots in this project. Use offset to page older goals.",
        PAGE_SCHEMA,
        True,
    ),
    (
        "nebula.work.goal",
        "Read one listed chat's Core-owned goal and any separate native harness goal snapshot. Native snapshots have no Butler goal_action control. Read before changing a Core goal.",
        CHAT_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.create_goal",
        "Create a draft goal in a listed chat after the operator requests one. Read chat first. Starting it is a separate goal_action.",
        CREATE_GOAL_SCHEMA,
        False,
    ),
    (
        "nebula.work.create_goal_conversation",
        "Create a new main assistant chat with a draft goal in the selected project. Choose a listed runtime, or omit backend, profile_id and model to run on "
        + BUTLER_GOAL_ROUTE_TEXT
        + ". A Codex harness always runs that route. Use harness_reasoning_effort for a harness, or reasoning_effort for a provider. Call goal_action to start the saved draft; creation alone does not start work.",
        START_GOAL_CONVERSATION_SCHEMA,
        False,
    ),
    (
        "nebula.work.propose_goal_chat",
        "Propose a new goal chat when the operator asks for work to be spun up: title, listed runtime and model (harness_reasoning_effort for a harness, reasoning_effort for a provider), objective, completion_criteria, MCP tools, and limits (time_budget_seconds, token_budget, step_budget, subagents). Core saves it as a durable draft the operator starts, edits or cancels; state=proposed means nothing runs yet, so tell the operator to press Start. Under this project's Delegate or Act authority Core starts it at once and returns state=started; report that it started. Prefer this over create_goal_conversation for operator requests. Omit the runtime to run on "
        + BUTLER_GOAL_ROUTE_TEXT
        + "; a Codex harness always runs that route.",
        PROPOSE_GOAL_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.update_goal",
        "Edit objective, criteria, plan, active plan step, resume instruction, closure review, or limits on a listed nonterminal goal after explicit operator instruction. Read goal first and pass its revision; omitted fields stay unchanged.",
        UPDATE_GOAL_SCHEMA,
        False,
    ),
    (
        "nebula.work.add_goal_note",
        "Add a supervisor note to a listed nonterminal Core goal after explicit operator instruction, without rewriting its objective. A note is one-off by default and is archived once the turn that heard it completes; set standing for a rule every later turn must follow. A note that stops or gates work (stop, halt, wait for the operator, make no tool calls) needs a release_condition. The note interrupts the step a running goal is on, including its command, so put related guidance in one note. delivery says when the agent hears it: next_step (a running provider turn, before its next model request), running_turn (a harness turn) or next_turn.",
        ADD_GOAL_NOTE_SCHEMA,
        False,
    ),
    (
        "nebula.work.goal_action",
        "Start, pause, resume, cancel, block, or complete one exact goal after explicit operator instruction. Read goal first and pass its revision. Completion requires actual summary and evidence; a started goal is not finished. A goal awaiting closure review (blocked, metadata.completion_proposal) is approved with complete, which accepts the stored proposal when summary and evidence are omitted, or sent back with resume and a reason the agent receives. Butler's complete needs a Core-recorded nebula.supervisor.independent_review of the current proposal first when the goal requires closure review or Butler steered it.",
        GOAL_ACTION_SCHEMA,
        False,
    ),
    (
        "nebula.work.handoff_goal",
        "Recover a paused harness goal after a pre-admission Plan before acting failure. Core checks zero tool effects, pending approvals, queue state, provider tools and privacy, then creates one linked provider draft. Read the source goal first and start the returned draft separately. Never use this to bypass a safety hold.",
        HANDOFF_GOAL_SCHEMA,
        False,
    ),
    (
        "nebula.work.create_goal_child",
        "Create an isolated draft child goal under one running, budgeted parent goal after explicit operator instruction. Read the parent goal first. Start the child separately with goal_action.",
        CREATE_GOAL_CHILD_SCHEMA,
        False,
    ),
    (
        "nebula.work.subagents",
        "List delegated chat subagents and native harness subagents separately from main chats. Native tasks have turn_id and task_id, and only advertise supported controls. Filter by parent_session_id or page older entries with offset and native_turn_offset.",
        SUBAGENT_LIST_SCHEMA,
        True,
    ),
    (
        "nebula.work.subagent",
        "Read one listed subagent's task, progress, result, pending approval or question, and parent chat.",
        SUBAGENT_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.start_subagent",
        "Give one listed main chat a new subagent with its own goal, when the operator asks or your mandate covers it. The main goal must be running. It is the main agent's subagent: it spends that goal's budget, follows its subagent runtime and limits, and reports to the main agent, which Core tells about it. It has the main agent's tools; capabilities selects tools, MCP servers, skills, knowledge or the command runtime when its goal needs only some of them. Pass request_id unchanged when retrying.",
        START_SUBAGENT_SCHEMA,
        False,
    ),
    (
        "nebula.work.update_subagent_goal",
        "Change the objective or completion criteria of one subagent's goal, or give it a goal when it has none. Read subagent first and pass its goal's revision (0 when it has no goal); omitted fields stay unchanged. The goal opens again: a working subagent hears it before its next step, a finished one starts another round. Core tells its main agent.",
        UPDATE_SUBAGENT_GOAL_SCHEMA,
        False,
    ),
    (
        "nebula.work.stop_subagent",
        "Stop one exact running subagent after explicit operator instruction. Read subagent first and verify the returned status.",
        SUBAGENT_TARGET_SCHEMA,
        False,
    ),
    (
        "nebula.work.stop_subagents",
        "Stop all active subagents directly delegated by one listed chat after explicit operator instruction. Read subagents first.",
        CHAT_TARGET_SCHEMA,
        False,
    ),
    (
        "nebula.work.native_subagent",
        "Read one native harness subagent listed by subagents, using its exact turn_id and task_id. Its control capability depends on the harness and live turn.",
        NATIVE_SUBAGENT_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.stop_native_subagent",
        "Stop one live native harness subagent only when native_subagent reports can_stop=true. This uses the harness's native task control, not delegated chat messaging.",
        NATIVE_SUBAGENT_TARGET_SCHEMA,
        False,
    ),
    (
        "nebula.work.queue",
        "Read one listed chat's saved follow-up queue, text, status, pause state, and revision.",
        CHAT_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.queue_action",
        "Pause, resume, remove, clear, retry, reorder, or edit queued follow-ups after explicit operator instruction. Read queue first and pass its revision. A queued item is not a completed response.",
        QUEUE_ACTION_SCHEMA,
        False,
    ),
    (
        "nebula.work.schedule",
        "Read a provider chat's recurring schedule, next run, enabled state, and revision. Read before changing it.",
        CHAT_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.create_schedule",
        "Create a recurring schedule for one provider chat after explicit operator instruction. Minimum interval is one hour; read back the saved next run.",
        CREATE_SCHEDULE_SCHEMA,
        False,
    ),
    (
        "nebula.work.set_schedule",
        "Enable or pause one exact recurring chat schedule after explicit operator instruction. Read schedule first and pass its revision.",
        SET_SCHEDULE_SCHEMA,
        False,
    ),
    (
        "nebula.work.chat_settings",
        "Read saved next-turn Assistant settings, revision, and available choices for a listed chat or session_id=self. Available MCP servers include their purpose and usable tools; tools_enabled alone does not attach an MCP browser.",
        CHAT_SETTINGS_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.assistant_defaults",
        "Read this project's saved Assistant defaults for future chats, revision, and available runtimes.",
        ASSISTANT_DEFAULTS_SCHEMA,
        True,
    ),
    (
        "nebula.work.set_assistant_defaults",
        "Change any saved Assistant default for future chats after reading the project revision. Existing chats keep their own next-turn settings.",
        SET_ASSISTANT_DEFAULTS_SCHEMA,
        False,
    ),
    (
        "nebula.work.set_chat_settings",
        "Change one listed chat's next-turn Assistant settings. Read chat_settings first and pass its revision. To switch the main harness, save its profile, model, advisory planning preference, MCP servers, and subagent together, then send a new message in the same chat. To change only the main model on the same harness, leave the subagent fields out unless the operator named the subagents: a goal's subagents keep the bulk tier its Work stage sets, and a cheaper subagent tier is usually why it was chosen. For a harness-to-provider switch, open the saved chat's Assistant settings and choose Provider after its response and subagents finish, its goal is paused or settled, and its queue is clear. This tool saves a choice but does not rebind a harness chat to a provider; read the Core chat binding and next turn before reporting a switch. A running turn and the operator's own queued messages keep their submitted settings; a message you queue with message_chat runs on the settings the chat has when it is sent. A runtime change saved during a turn (pending_runtime_switch) applies before that message, unless an operator message is queued, or it changes the harness profile or provider while the chat's subagents are still running: then the message runs on the old settings, so do not promise the new ones for its turn.",
        SET_CHAT_SETTINGS_SCHEMA,
        False,
    ),
    (
        "nebula.work.require_plan",
        "Ask one exact agent, goal, child round, or turn to share a task plan. The request does not restrict tools or block work. Read current Core evidence and revision first, and record a concrete reason. An active harness turn receives this on its next turn.",
        REQUIRE_PLAN_SCHEMA,
        False,
    ),
    (
        "nebula.work.mission",
        "Read the saved status and tasks for one listed mission.",
        MISSION_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.browser_sessions",
        "Page this project's active browser sessions before starting a scoped passive-inspection mission. The listing excludes page content and secrets; only sessions marked eligible can be used.",
        PAGE_SCHEMA,
        True,
    ),
    (
        "nebula.work.start_chat",
        "Queue a separate Core-owned assistant chat for this project. Use a listed runtime. Core shares host-load calibration with missions and defers execution while CPU or memory capacity is low. Queued work starts automatically after recovery. For provider chats, tools_enabled grants the usual project tools; use only when the operator requested work. Peer messaging starts off. Read saved status before claiming work has started or finished.",
        START_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.message_chat",
        "Send a durable next message to a main assistant chat, or steer its active harness turn when supported. Immediate guidance to a busy Grok chat is held and not delivered; read fresh state and send again when idle. A new idle turn applies saved next-turn settings and may rebind the same chat to another harness. For delegated subagents and goal children, message the parent main agent instead. Delivery is not a completed answer; use await_chat_result with item_id for queued delivery or turn_id for immediate delivery to inspect the saved reply.",
        MESSAGE_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.await_chat_result",
        "Wait up to 25 seconds for one message_chat result. Use item_id for queued delivery or turn_id for immediate delivery. Return the exact saved assistant reply when available. If still in progress, call again or report that it is running; never invent a completed result.",
        AWAIT_CHAT_RESULT_SCHEMA,
        True,
    ),
    (
        "nebula.work.holds",
        "Read this project's holds: whether the whole project is held, and which chats are on hold, by batch.",
        {"type": "object", "additionalProperties": False, "properties": {}},
        True,
    ),
    (
        "nebula.work.hold_chats",
        "Put listed chats on hold at once, or all_active=true for every chat with a running goal or response. A hold pauses each chat's goal, its subagents, queued follow-ups and schedules; running steps get a short grace period, then stop. New chats and goals in the project still start, so use this when priorities shift. Act when the operator asks; no confirmation is needed. Returns a batch_id for releasing them together.",
        HOLD_CHATS_SCHEMA,
        False,
    ),
    (
        "nebula.work.release_chats",
        "Release held chats by batch_id or session_ids. Core resumes exactly the goals the hold paused; stopped steps are not replayed, each goal continues from its saved progress.",
        RELEASE_CHATS_SCHEMA,
        False,
    ),
    (
        "nebula.work.hold_project",
        "Hold the whole project: nothing starts in it, including new chats, until released. For a priority shift inside a project, use hold_chats instead.",
        HOLD_PROJECT_SCHEMA,
        False,
    ),
    (
        "nebula.work.release_project",
        "Release the project-wide hold and resume exactly the goals it paused.",
        RELEASE_PROJECT_SCHEMA,
        False,
    ),
    (
        "nebula.work.stop_chat",
        "Stop the selected assistant chat's active turn only. Queued follow-ups are separate.",
        CHAT_TARGET_SCHEMA,
        False,
    ),
    (
        "nebula.work.start_mission",
        "Start a Core-owned mission for this project using a listed runtime. For passive browser inspection, first list active sessions and provide the exact session, in-scope targets, passive risk class and lease limits. Credential grants and active testing remain operator-controlled. Core checks scope and creates the lease. The result means saved and queued or running, not finished.",
        START_MISSION_SCHEMA,
        False,
    ),
    (
        "nebula.work.steer_mission",
        "Guide an active harness mission. Native provider missions cannot be live-steered.",
        STEER_MISSION_SCHEMA,
        False,
    ),
    (
        "nebula.work.stop_mission",
        "Stop one selected mission and read back its Core status.",
        MISSION_TARGET_SCHEMA,
        False,
    ),
    (
        "nebula.work.attention",
        "List pending approvals and questions in the selected project's assistant chats and missions, and decisions whose delivery is unknown after a worker stopped. Use this before choosing a request; do not guess IDs.",
        EMPTY_SCHEMA,
        True,
    ),
    (
        "nebula.work.approval",
        "Read the exact pending approval, risk, target, expected effects and delivery status before deciding or resolving. Use an action_id from nebula.work.attention.",
        ACTION_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.decide_approval",
        "Approve, reject, or stop one exact pending chat or mission request after the operator explicitly directs that decision. Under project Act authority, background Butler may approve only its triggering local-read or passive request after reading the exact approval. Pass its revision. A saved approval is not proof that the work finished.",
        DECIDE_APPROVAL_SCHEMA,
        False,
    ),
    (
        "nebula.work.resolve_delivery",
        "Record the operator's outcome for one decision whose adapter delivery is unknown because its project worker stopped mid-handoff (attention kind unconfirmed_delivery). Only on the operator's explicit instruction, after they checked the harness: delivered means it received the decision; discarded means treat it as not delivered. Read nebula.work.approval first and pass its revision. Core never sends the decision again; a discarded one needs a new response to redo the work. Resolving lets the project retire, hand off and shut down again.",
        RESOLVE_DELIVERY_SCHEMA,
        False,
    ),
    (
        "nebula.work.question",
        "Read one pending harness question, its answer choices and revision. Use an action_id from nebula.work.attention.",
        ACTION_TARGET_SCHEMA,
        True,
    ),
    (
        "nebula.work.answer_question",
        "Answer, decline, or cancel one pending harness question only on the operator's explicit instruction. Read nebula.work.question first and pass its revision. Secret answers must use the private chat or mission UI.",
        ANSWER_QUESTION_SCHEMA,
        False,
    ),
    (
        "nebula.work.update_chat",
        "Rename, archive, restore, pin, unpin, or flag one listed assistant chat. Use flag_color=null to clear a flag. Read nebula.work.chat first and pass its revision. Active turns must finish or stop before changing archive state.",
        UPDATE_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.set_priority",
        "Mark one chat (session_id) or, without session_id, the whole project as high or normal priority. High-priority work, including its subagents, is taken first wherever it waits for provider, tool, Host command or worker capacity; nothing running is interrupted. Once any goal is high, Butler's scheduled check-ins cover only high-priority goals. Act when the operator asks; no confirmation is needed. Review and unblock high-priority chats before others.",
        SET_PRIORITY_SCHEMA,
        False,
    ),
    (
        "nebula.work.rewind_chat",
        "Retract one exact saved user message and every later message in the same main chat after explicit operator instruction. Read nebula.work.chat_messages and pass its current revision. Core refuses active responses and stale revisions. Sending edited text is a separate nebula.work.message_chat action; verify each result separately. Interactive Butler only.",
        REWIND_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.fork_chat",
        "Fork a listed assistant chat through one saved message after explicit operator instruction. Read the chat for its revision and message ID first; the new chat shares project files but has its own transcript and runtime session.",
        FORK_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.delete_chat",
        "Permanently delete one listed assistant chat after explicit operator instruction. Read the exact chat and pass its revision and title; Core rejects active turns, running subagents and stale revisions.",
        DELETE_CHAT_SCHEMA,
        False,
    ),
    (
        "nebula.work.retry_chat_turn",
        "Start a linked retry of one failed, cancelled or interrupted harness chat turn after explicit operator instruction. Read the chat for the exact turn ID and revision. An existing saved retry is returned instead of starting duplicate work.",
        RETRY_CHAT_TURN_SCHEMA,
        False,
    ),
    (
        "nebula.work.retry_mission",
        "Retry one terminal mission after reading nebula.work.mission and passing its revision. A matching saved retry is returned instead of starting duplicate work. Remote MCP result transfer requires the operator's explicit consent.",
        RETRY_MISSION_SCHEMA,
        False,
    ),
)

_DIRECT_WORK_NAMES = frozenset(
    {
        "nebula.work.catalog",
        "nebula.work.overview",
        "nebula.work.start_mission",
    }
)
_MANAGED_WORK_NAMES = frozenset(
    name for name, *_ in _ALL_WORK_TOOLS if name not in _DIRECT_WORK_NAMES
)

# Advertise a compact gateway for most controls. Their full schemas are fetched
# through catalog when needed; sending them on every turn would consume a small
# model's context before the operator can ask a question.
WORK_TOOLS: tuple[tuple[str, str, dict[str, Any], bool], ...] = (
    *(item for item in _ALL_WORK_TOOLS if item[0] not in _MANAGED_WORK_NAMES),
    (
        "nebula.work.manage",
        "Read or change this project's chats, Work board items, Assistant settings, missions, goals, subagents, follow-up queues, or schedules. Use nebula.work.catalog for exact fields, then pass operation and arguments here. Read before writes, use saved revisions, and check the saved result before claiming completion.",
        MANAGE_SCHEMA,
        False,
    ),
)


# Hold controls follow the operator's priorities: interactive Butler uses them
# at once, background Butler never does.
HOLD_OPERATIONS = frozenset(
    {
        "nebula.work.hold_chats",
        "nebula.work.release_chats",
        "nebula.work.hold_project",
        "nebula.work.release_project",
    }
)


def _hold_summary(project_id: str, view: dict[str, Any]) -> dict[str, Any]:
    hold = view.get("hold") or {}
    return {
        "project_id": project_id,
        "project_held": bool(view.get("held")),
        "project_hold": (
            {key: hold.get(key) for key in ("id", "status", "reason", "grace_until")}
            if view.get("held")
            else None
        ),
        "chat_holds": [
            {
                key: item.get(key)
                for key in ("id", "session_id", "batch_id", "status", "reason")
            }
            for item in view.get("chat_holds", [])
        ],
        "active_turns": view.get("active_turns"),
        "running_goals": view.get("running_goals"),
    }


async def dispatch_work_tool(
    work: ControlAssistantWork,
    project_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    caller_session_id: str | None = None,
) -> dict[str, Any]:
    if name == "nebula.work.catalog":
        return await work.catalog(project_id, arguments.get("operation"))
    if name == "nebula.work.manage":
        operation = _text(arguments.get("operation"), "operation", 200)
        if operation not in _MANAGED_WORK_NAMES:
            raise ValueError("choose a managed operation from nebula.work.catalog")
        payload = arguments.get("arguments")
        if not isinstance(payload, dict):
            raise ValueError("provide arguments for the managed operation")
        return await dispatch_work_tool(
            work, project_id, operation, payload, caller_session_id=caller_session_id
        )
    if name == "nebula.work.overview":
        return await work.overview(project_id)
    if name == "nebula.work.host_load":
        return await work.host_load(project_id, arguments)
    if name == "nebula.work.host_pressure":
        return await work.host_pressure(project_id, arguments)
    if name == "nebula.work.host_cpu_budget":
        return await work.host_cpu_budget(project_id, arguments)
    if name == "nebula.work.browser_sessions":
        return await work.browser_sessions(project_id, arguments.get("offset", 0))
    if name == "nebula.work.chats":
        return await work.chats(
            project_id, arguments.get("offset", 0), arguments.get("query")
        )
    if name == "nebula.work.chat_messages":
        return await work.chat_messages(project_id, arguments)
    if name == "nebula.work.work_items":
        return await work.work_items(project_id, arguments.get("offset", 0))
    if name == "nebula.work.work_item":
        return await work.work_item(project_id, arguments)
    if name == "nebula.work.work_setting":
        return await work.work_setting(project_id)
    if name == "nebula.work.work_stages":
        return await work.work_stages(project_id)
    if name == "nebula.work.set_work_stages":
        return await work.set_work_stages(project_id, arguments)
    if name == "nebula.work.set_work_setting":
        return await work.set_work_setting(project_id, arguments)
    if name == "nebula.work.set_stage_summaries":
        return await work.set_stage_summaries(project_id, arguments)
    if name == "nebula.work.work_updates":
        return await work.work_updates(project_id, arguments)
    if name == "nebula.work.work_update":
        return await work.work_update(project_id, arguments)
    if name == "nebula.work.create_work_item":
        return await work.create_work_item(project_id, arguments)
    if name == "nebula.work.update_work_item":
        return await work.update_work_item(project_id, arguments)
    if name == "nebula.work.check_in_work_item":
        return await work.check_in_work_item(project_id, arguments)
    if name == "nebula.work.harness_quota":
        return await work.harness_quota(project_id, arguments)
    if name == "nebula.work.chat":
        return await work.chat_detail(project_id, arguments.get("session_id"))
    if name == "nebula.work.timeline":
        return await work.timeline.read(project_id, arguments)
    if name == "nebula.work.goals":
        return await work.goals_overview(project_id, arguments.get("offset", 0))
    if name == "nebula.work.goal":
        return await work.goal_detail(project_id, arguments.get("session_id"))
    if name == "nebula.work.create_goal":
        return await work.create_goal(project_id, arguments)
    if name == "nebula.work.create_goal_conversation":
        return await work.create_goal_conversation(project_id, arguments)
    if name == "nebula.work.propose_goal_chat":
        return await work.propose_goal_chat(
            project_id, arguments, caller_session_id=caller_session_id
        )
    if name == "nebula.work.update_goal":
        return await work.update_goal(project_id, arguments)
    if name == "nebula.work.add_goal_note":
        return await work.add_goal_note(project_id, arguments)
    if name == "nebula.work.goal_action":
        return await work.goal_action(project_id, arguments)
    if name == "nebula.work.handoff_goal":
        return await work.handoff_goal(project_id, arguments)
    if name == "nebula.work.create_goal_child":
        return await work.create_goal_child(project_id, arguments)
    if name == "nebula.work.subagents":
        return await work.subagents_overview(project_id, arguments)
    if name == "nebula.work.subagent":
        return await work.subagent_detail(project_id, arguments.get("subagent_id"))
    if name == "nebula.work.start_subagent":
        return await work.start_subagent(project_id, arguments)
    if name == "nebula.work.update_subagent_goal":
        return await work.update_subagent_goal(project_id, arguments)
    if name == "nebula.work.stop_subagent":
        return await work.stop_subagent(project_id, arguments.get("subagent_id"))
    if name == "nebula.work.stop_subagents":
        return await work.stop_subagents(project_id, arguments.get("session_id"))
    if name == "nebula.work.native_subagent":
        return await work.native_subagent_detail(project_id, arguments)
    if name == "nebula.work.stop_native_subagent":
        return await work.stop_native_subagent(project_id, arguments)
    if name == "nebula.work.queue":
        return await work.queue_detail(project_id, arguments.get("session_id"))
    if name == "nebula.work.queue_action":
        return await work.queue_action(project_id, arguments)
    if name == "nebula.work.schedule":
        return await work.schedule_detail(project_id, arguments.get("session_id"))
    if name == "nebula.work.create_schedule":
        return await work.create_schedule(project_id, arguments)
    if name == "nebula.work.set_schedule":
        return await work.set_schedule(project_id, arguments)
    if name == "nebula.work.chat_settings":
        return await work.chat_settings(project_id, arguments.get("session_id"))
    if name == "nebula.work.assistant_defaults":
        return await work.assistant_defaults(project_id)
    if name == "nebula.work.set_assistant_defaults":
        return await work.set_assistant_defaults(project_id, arguments)
    if name == "nebula.work.set_chat_settings":
        return await work.set_chat_settings(project_id, arguments)
    if name == "nebula.work.require_plan":
        return await work.require_plan(project_id, arguments)
    if name == "nebula.work.mission":
        return await work.mission_detail(project_id, arguments.get("run_id"))
    if name == "nebula.work.start_chat":
        return await work.start_chat(project_id, arguments)
    if name == "nebula.work.message_chat":
        return await work.message_chat(project_id, arguments)
    if name == "nebula.work.await_chat_result":
        return await work.await_chat_result(project_id, arguments)
    if name == "nebula.work.holds":
        return await work.holds(project_id)
    if name == "nebula.work.hold_chats":
        return await work.hold_chats(project_id, arguments)
    if name == "nebula.work.release_chats":
        return await work.release_chats(project_id, arguments)
    if name == "nebula.work.hold_project":
        return await work.hold_project(project_id, arguments)
    if name == "nebula.work.release_project":
        return await work.release_project(project_id, arguments)
    if name == "nebula.work.stop_chat":
        return await work.stop_chat(project_id, arguments.get("session_id"))
    if name == "nebula.work.start_mission":
        return await work.start_mission(project_id, arguments)
    if name == "nebula.work.steer_mission":
        return await work.steer_mission(project_id, arguments)
    if name == "nebula.work.stop_mission":
        return await work.stop_mission(project_id, arguments.get("run_id"))
    if name == "nebula.work.attention":
        return await work.attention(project_id)
    if name == "nebula.work.approval":
        return await work.approval_detail(project_id, arguments.get("action_id"))
    if name == "nebula.work.decide_approval":
        return await work.decide_approval(project_id, arguments)
    if name == "nebula.work.resolve_delivery":
        return await work.resolve_delivery(project_id, arguments)
    if name == "nebula.work.question":
        return await work.question_detail(project_id, arguments.get("action_id"))
    if name == "nebula.work.answer_question":
        return await work.answer_question(project_id, arguments)
    if name == "nebula.work.update_chat":
        return await work.update_chat(project_id, arguments)
    if name == "nebula.work.set_priority":
        return await work.set_priority(project_id, arguments)
    if name == "nebula.work.rewind_chat":
        return await work.rewind_chat(project_id, arguments)
    if name == "nebula.work.fork_chat":
        return await work.fork_chat(project_id, arguments)
    if name == "nebula.work.delete_chat":
        return await work.delete_chat(project_id, arguments)
    if name == "nebula.work.retry_chat_turn":
        return await work.retry_chat_turn(project_id, arguments)
    if name == "nebula.work.retry_mission":
        return await work.retry_mission(project_id, arguments)
    raise ValueError("work tool is not available")
