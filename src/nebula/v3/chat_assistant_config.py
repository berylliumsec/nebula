"""Saved next-turn choices shared by chat UI and Nebula work control."""

from __future__ import annotations

from .runtime_holds import routable
from .async_utils import MaybeAsync

from .async_utils import resolve_workspace

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator

from .domain import (
    ChatBackend,
    ChatSession,
    Engagement,
    HarnessProfile,
    HarnessSession,
    NebulaModel,
    ProviderProfile,
    ScopePolicy,
)
from .mcp import resolve_mcp_profiles
from .native_hooks import discover_native_hooks, snapshot_native_hook
from .providers import ReasoningEffort, SubagentEffort
from .storage import NebulaStore, NotFoundError

if TYPE_CHECKING:
    from .chat import ChatRuntimeSwitchPreflight


class ChatAssistantConfigPatch(NebulaModel):
    """Only choices that the ordinary Assistant settings can apply next turn."""

    backend: ChatBackend | None = None
    profile_id: str | None = Field(default=None, min_length=1, max_length=200)
    model: str | None = Field(default=None, min_length=1, max_length=500)
    reasoning_effort: ReasoningEffort | None = None
    harness_reasoning_effort: str | None = Field(default=None, max_length=100)
    harness_service_tier: str | None = Field(default=None, max_length=100)
    harness_mode: str | None = Field(default=None, max_length=100)
    harness_cyber_access_program: (
        Literal["automatic", "standard", "daybreakBlue", "daybreakRed"] | None
    ) = None
    mcp_server_ids: list[str] | None = Field(default=None, max_length=64)
    excluded_mcp_server_ids: list[str] | None = Field(default=None, max_length=64)
    mcp_context_mode: Literal["on_demand", "always_loaded"] | None = None
    hook_ids: list[str] | None = Field(default=None, max_length=32)
    include_knowledge: bool | None = None
    allow_cloud_knowledge: bool | None = None
    tools_enabled: bool | None = None
    planning_enabled: bool | None = None
    allow_subagents: bool | None = None
    allow_agent_messaging: bool | None = None
    max_active_subagents: int | None = Field(default=None, ge=1, le=100)
    subagent_provider_id: str | None = Field(default=None, max_length=200)
    subagent_harness_profile_id: str | None = Field(default=None, max_length=200)
    subagent_model: str | None = Field(default=None, max_length=500)
    subagent_reasoning_effort: SubagentEffort | None = None

    @model_validator(mode="after")
    def changes_something(self) -> "ChatAssistantConfigPatch":
        if not self.model_fields_set:
            raise ValueError("choose at least one Assistant setting to change")
        if (
            "mcp_context_mode" in self.model_fields_set
            and self.mcp_context_mode is None
        ):
            raise ValueError("choose on_demand or always_loaded for MCP tool context")
        for field in ("mcp_server_ids", "excluded_mcp_server_ids", "hook_ids"):
            values = getattr(self, field)
            if values is not None and len(values) != len(set(values)):
                raise ValueError(f"{field} contains duplicates")
        return self


async def chat_request_settings(
    store: NebulaStore, session: ChatSession
) -> dict[str, Any]:
    """The request fields a message Butler sends takes from the chat's settings."""

    settings = await chat_assistant_config(store, session)
    harness = settings["backend"] == ChatBackend.HARNESS.value
    profile_id = settings["profile_id"]
    profile = await store.get(
        HarnessProfile if harness else ProviderProfile, profile_id
    )
    return {
        "backend": ChatBackend(settings["backend"]),
        "provider_id": None if harness else profile_id,
        "harness_profile_id": profile_id if harness else None,
        "model": settings["model"],
        "tools_enabled": bool(settings["tools_enabled"]),
        "planning_enabled": bool(settings["planning_enabled"]),
        "mcp_server_ids": settings["mcp_server_ids"],
        "mcp_context_mode": settings["mcp_context_mode"],
        "hook_ids": [] if harness else settings["hook_ids"],
        "include_knowledge": settings["include_knowledge"],
        "allow_cloud_knowledge": settings["allow_cloud_knowledge"],
        "allow_cloud_tool_results": profile.privacy.auto_share_tool_results,
        "reasoning_effort": None if harness else settings["reasoning_effort"],
        "allow_subagents": settings["allow_subagents"],
        "allow_agent_messaging": settings["allow_agent_messaging"],
        "max_active_subagents": settings["max_active_subagents"],
        "subagent_reasoning_effort": settings["subagent_reasoning_effort"],
        **{
            key: settings[key] if harness else None
            for key in (
                "harness_reasoning_effort",
                "harness_service_tier",
                "harness_mode",
                "harness_cyber_access_program",
                "subagent_provider_id",
                "subagent_harness_profile_id",
                "subagent_model",
            )
        },
    }


async def chat_assistant_config(
    store: NebulaStore, session: ChatSession, *, butler_default: bool = True
) -> dict[str, Any]:
    """Read Core's saved next-turn choice, or derive the last effective turn.

    ``butler_default=False`` reads only what was saved, for unattended work
    that must not delegate unless the operator explicitly chose it.
    """

    metadata = session.metadata
    saved = metadata.get("assistant_config")
    options = metadata.get("harness_runtime_options")
    if session.backend == ChatBackend.HARNESS and session.harness_session_id:
        harness = await store.get(HarnessSession, session.harness_session_id)
        options = harness.metadata.get("runtime_options", options)
    runtime_options = options if isinstance(options, dict) else {}
    subagent = metadata.get("provider_subagent")
    subagent_options = subagent if isinstance(subagent, dict) else {}
    current: dict[str, Any] = {
        "backend": session.backend.value,
        "profile_id": session.provider_profile_id
        if session.backend == ChatBackend.PROVIDER
        else session.harness_profile_id,
        "model": session.model,
        "reasoning_effort": metadata.get("reasoning_effort"),
        "harness_reasoning_effort": runtime_options.get("reasoning_effort"),
        "harness_service_tier": runtime_options.get("service_tier"),
        "harness_mode": metadata.get("harness_mode"),
        "harness_cyber_access_program": runtime_options.get("cyber_access_program")
        or "automatic",
        "mcp_server_ids": list(metadata.get("mcp_server_ids") or []),
        "excluded_mcp_server_ids": list(metadata.get("excluded_mcp_server_ids") or []),
        "mcp_context_mode": metadata.get("mcp_context_mode", "on_demand"),
        "hook_ids": list(metadata.get("hook_ids") or []),
        "include_knowledge": metadata.get("include_knowledge", True),
        "allow_cloud_knowledge": metadata.get("allow_cloud_knowledge", False),
        "tools_enabled": metadata.get("tools_enabled", False),
        "planning_enabled": bool(metadata.get("planning_enabled", False)),
        "allow_subagents": bool(
            subagent_options
            if session.backend == ChatBackend.HARNESS
            else metadata.get("allow_subagents")
        ),
        "allow_agent_messaging": metadata.get("allow_agent_messaging") is True,
        "max_active_subagents": metadata.get("max_active_subagents")
        if session.backend == ChatBackend.PROVIDER
        else subagent_options.get("max_active"),
        "subagent_provider_id": subagent_options.get("provider_profile_id"),
        "subagent_harness_profile_id": subagent_options.get("harness_profile_id"),
        "subagent_model": subagent_options.get("model"),
        "subagent_reasoning_effort": metadata.get("subagent_reasoning_effort")
        or subagent_options.get("reasoning_effort"),
    }
    if isinstance(saved, dict):
        current.update({key: value for key, value in saved.items() if key in current})
        if current["subagent_provider_id"] and current["subagent_harness_profile_id"]:
            # Settings saved before the composer cleared the other runtime can
            # name both; the conversation's own subagent choice says which.
            keep_provider = bool(subagent_options.get("provider_profile_id")) or (
                not subagent_options.get("harness_profile_id")
                and session.backend == ChatBackend.PROVIDER
            )
            current[
                "subagent_harness_profile_id"
                if keep_provider
                else "subagent_provider_id"
            ] = None
    if (
        butler_default
        and butler_delegates_by_default(session)
        and current["backend"] == "provider"
    ):
        current["allow_subagents"] = True
    return current


def is_main_butler(session: ChatSession) -> bool:
    """Butler's own conversation, not a recovery case or one of its subagents."""

    return (
        session.metadata.get("control_assistant") is True
        and not session.parent_session_id
        and not session.metadata.get("butler_recovery_case_id")
    )


def butler_delegates_by_default(session: ChatSession) -> bool:
    """Butler on a provider model delegates to subagents until told otherwise.

    Older saved settings recorded ``allow_subagents: false`` without an
    operator choice, so only ``butler_allow_subagents`` counts as one.
    """

    return is_main_butler(session) and "butler_allow_subagents" not in session.metadata


async def validate_chat_assistant_selection(
    store: NebulaStore,
    session: ChatSession,
    selected: dict[str, Any],
    *,
    workspace_resolver: MaybeAsync[[str], Path] | None = None,
) -> None:
    """Revalidate a selection before saving it or activating deferred work."""
    backend = selected["backend"]
    if backend not in {"provider", "harness"}:
        raise ValueError("choose Provider or Agent harness")
    profile_id = selected["profile_id"]
    model = selected["model"]
    if not isinstance(profile_id, str) or not isinstance(model, str):
        raise ValueError("choose an enabled runtime and listed model")
    if backend == "provider":
        provider_profile = await store.get(ProviderProfile, profile_id)
        if not routable(provider_profile) or (
            provider_profile.model_allowlist
            and model not in provider_profile.model_allowlist
        ):
            raise ValueError("choose an enabled provider and one of its allowed models")
        if session.metadata.get(
            "control_assistant"
        ) is True and not provider_profile.tools_verified_for(model):
            raise ValueError("Butler needs a provider model verified for tools")
        if selected["tools_enabled"] and not provider_profile.tools_verified_for(model):
            raise ValueError("this provider model is not verified for command tools")
    else:
        harness_profile = await store.get(HarnessProfile, profile_id)
        if (
            not routable(harness_profile)
            or model not in harness_profile.capabilities.models
        ):
            raise ValueError(
                "choose an enabled harness and one of its advertised models"
            )
        options = next(
            (
                item
                for item in harness_profile.capabilities.model_options
                if item.model == model
            ),
            None,
        )
        effort = selected["harness_reasoning_effort"]
        tier = selected["harness_service_tier"]
        cyber = selected["harness_cyber_access_program"]
        mode = selected["harness_mode"]
        if effort and (
            options is None
            or effort not in {item.id for item in options.reasoning_efforts}
        ):
            raise ValueError(
                "the selected harness model does not advertise that effort"
            )
        if tier and (
            options is None or tier not in {item.id for item in options.service_tiers}
        ):
            raise ValueError("the selected harness model does not advertise that speed")
        if (
            cyber
            and cyber != "automatic"
            and (options is None or cyber not in (options.cyber_access_programs or []))
        ):
            raise ValueError(
                "this Codex account and model do not advertise that cyber access"
            )
        if mode and mode not in harness_profile.capabilities.modes:
            raise ValueError("the selected harness does not advertise that mode")
    project = await store.get(Engagement, session.engagement_id)
    scope = (
        (await store.get(ScopePolicy, project.scope_policy_id))
        if project.scope_policy_id
        else None
    )
    if scope is not None and scope.engagement_id != project.id:
        raise ValueError("the project scope belongs to another project")
    if backend == "harness":
        if scope and scope.local_only and not harness_profile.privacy.local_only:
            raise ValueError("the project is local-only and cannot use this harness")
        if selected["mcp_server_ids"] and not harness_profile.capabilities.mcp:
            raise ValueError("the selected harness no longer supports MCP tools")
        if (
            selected["mcp_server_ids"] or selected["allow_agent_messaging"]
        ) and not harness_profile.privacy.local_only:
            if not harness_profile.privacy.permits_sensitive_data:
                raise ValueError("the harness does not permit project tool results")
            if not (
                session.metadata.get("allow_cloud_tool_results")
                or harness_profile.privacy.auto_share_tool_results
            ):
                raise ValueError("remote harness tools require operator confirmation")
    (
        await resolve_mcp_profiles(
            store,
            selected["mcp_server_ids"],
            engagement_id=session.engagement_id,
            bypass_permissions=bool(scope and scope.bypass_permissions),
        )
    )
    if selected["hook_ids"]:
        if workspace_resolver is None:
            raise ValueError("the project workspace is unavailable for hook discovery")
        catalog = discover_native_hooks(
            (await resolve_workspace(workspace_resolver, session.engagement_id))
        )
        for hook_id in selected["hook_ids"]:
            snapshot_native_hook(hook_id, catalog)
    if selected["allow_subagents"] and (
        backend == "harness"
        or selected["subagent_provider_id"]
        or selected["subagent_harness_profile_id"]
    ):
        provider_id = selected["subagent_provider_id"]
        harness_id = selected["subagent_harness_profile_id"]
        child_model = selected["subagent_model"]
        if bool(provider_id) == bool(harness_id) or not child_model:
            raise ValueError("choose one listed subagent runtime and model")
        if provider_id:
            child_profile = await store.get(ProviderProfile, provider_id)
            # An empty allowlist allows any model, as for the main runtime.
            if not routable(child_profile) or (
                child_profile.model_allowlist
                and child_model not in child_profile.model_allowlist
            ):
                raise ValueError("choose an enabled subagent provider and listed model")
        else:
            child_harness = await store.get(HarnessProfile, harness_id)
            if (
                not routable(child_harness)
                or child_model not in child_harness.capabilities.models
            ):
                raise ValueError("choose an enabled subagent harness and listed model")
    if selected["allow_agent_messaging"] and (
        session.metadata.get("subagent_id") or session.metadata.get("side_chat")
    ):
        raise ValueError("agent messaging is available only to main chats")


async def _drop_unfit_carried_choices(
    store: NebulaStore,
    current: dict[str, Any],
    selected: dict[str, Any],
    changes: dict[str, Any],
) -> None:
    """Reset choices carried from the old runtime that the new one cannot use.

    A partial runtime change (Butler's bulk switch, goal routing) names only
    the runtime, so the chat's harness options and its subagent setting from
    the old runtime would otherwise be judged against the new one and refused.
    Choices the request names are left for validation to judge.
    """
    if selected["backend"] != "harness" or not isinstance(selected["profile_id"], str):
        return
    try:
        harness = await store.get(HarnessProfile, selected["profile_id"])
    except NotFoundError:  # validation names the unknown harness
        return
    options = next(
        (
            item
            for item in harness.capabilities.model_options
            if item.model == selected["model"]
        ),
        None,
    )
    advertised: dict[str, set[str]] = {
        "harness_reasoning_effort": {item.id for item in options.reasoning_efforts}
        if options
        else set(),
        "harness_service_tier": {item.id for item in options.service_tiers}
        if options
        else set(),
        "harness_mode": set(harness.capabilities.modes),
    }
    for key, values in advertised.items():
        if key not in changes and selected[key] not in values:
            selected[key] = None
    programs = set(options.cyber_access_programs or []) if options else set()
    if (
        "harness_cyber_access_program" not in changes
        and selected["harness_cyber_access_program"] not in programs
    ):
        selected["harness_cyber_access_program"] = "automatic"
    # A harness cannot delegate to "its own model", so same-model delegation
    # from a provider chat turns off unless the request names a runtime.
    named = {"allow_subagents", "subagent_provider_id", "subagent_harness_profile_id"}
    if (
        current["backend"] == "provider"
        and selected["allow_subagents"]
        and not named & changes.keys()
        and not selected["subagent_provider_id"]
        and not selected["subagent_harness_profile_id"]
    ):
        selected["allow_subagents"] = False


# Moving a harness chat to a provider resets these unless the request names them.
PROVIDER_CHOICES = frozenset(
    {"reasoning_effort", "allow_subagents", "mcp_server_ids", "hook_ids"}
)


async def update_chat_assistant_config(
    store: NebulaStore,
    session: ChatSession,
    patch: ChatAssistantConfigPatch,
    *,
    expected_revision: int,
    workspace_resolver: MaybeAsync[[str], Path] | None = None,
    preserve_selection: bool = False,
    confirmation_token: str | None = None,
    reviewed: ChatRuntimeSwitchPreflight | None = None,
    accept_compaction: bool = False,
    pin_reasoning_effort: bool = False,
) -> ChatSession:
    """Validate every supplied choice, save atomically, and retain chat binding.

    ``pin_reasoning_effort`` marks a provider effort Butler chose for this
    chat's task, which Goal models routing then keeps; clearing it unpins.

    ``accept_compaction`` confirms a context compaction the switch needs (see
    ``RuntimeSwitchService.select``).

    ``preserve_selection`` keeps the MCP, hook and subagent choices of this
    selection when it moves a harness chat to a provider, which otherwise
    resets those this patch does not name; goal runtime routing passes the
    goal's own selection.
    """

    if (
        session.metadata.get("side_chat") is True
        or session.metadata.get("temporary_assistant") is True
    ):
        raise ValueError("Assistant settings are available on saved main chats")
    if isinstance(session.metadata.get("archived_at"), str):
        raise ValueError("unarchive this chat before changing Assistant settings")
    if expected_revision != session.revision:
        from .tools import GuidedToolError

        class SettingsRevisionChanged(GuidedToolError, ValueError):
            pass

        raise SettingsRevisionChanged(
            "conversation changed; read its Assistant settings and try again",
            code="chat_settings_revision_changed",
            category="conflict",
            problem=(
                f"The chat is at revision {session.revision}, not "
                f"{expected_revision}: it changed after you read its settings. "
                "Nothing was changed."
            ),
            next_action=(
                "Read the chat's Assistant settings again and send the change at "
                "the revision that read returns."
            ),
            field="expected_revision",
            before_execution=True,
        )
    current = await chat_assistant_config(store, session)
    changes = patch.model_dump(exclude_unset=True, mode="json")
    selected = {**current, **changes}
    if selected["backend"] == "provider":
        included = set(selected["mcp_server_ids"] or [])
        excluded = set(selected["excluded_mcp_server_ids"] or [])
        if "mcp_server_ids" in changes:
            excluded.update(set(current["mcp_server_ids"]) - included)
        if included & set(changes.get("excluded_mcp_server_ids") or []):
            raise ValueError("an MCP server cannot be selected and excluded")
        selected["excluded_mcp_server_ids"] = sorted(excluded - included)
    if changes.get("subagent_provider_id") and changes.get(
        "subagent_harness_profile_id"
    ):
        raise ValueError("choose one subagent runtime")
    if changes.get("subagent_provider_id"):
        selected["subagent_harness_profile_id"] = None
    elif changes.get("subagent_harness_profile_id"):
        selected["subagent_provider_id"] = None
    if ("backend" in changes or "profile_id" in changes) and "model" not in changes:
        raise ValueError("choose a listed model when changing runtime")
    if {"backend", "profile_id", "model"} & changes.keys():
        await _drop_unfit_carried_choices(store, current, selected, changes)
    if (
        butler_delegates_by_default(session)
        and "allow_subagents" not in changes
        and selected["backend"] == "harness"
        and not selected["subagent_provider_id"]
    ):
        # The provider default does not carry over to a harness, whose
        # subagents need an explicit provider model.
        selected["allow_subagents"] = False
    await validate_chat_assistant_selection(
        store, session, selected, workspace_resolver=workspace_resolver
    )
    backend = selected["backend"]
    metadata = {**session.metadata, "assistant_config": selected}
    if is_main_butler(session) and "allow_subagents" in changes:
        metadata["butler_allow_subagents"] = selected["allow_subagents"]
    for key in (
        "mcp_server_ids",
        "excluded_mcp_server_ids",
        "mcp_context_mode",
        "hook_ids",
        "reasoning_effort",
        "allow_agent_messaging",
        "subagent_reasoning_effort",
        "include_knowledge",
        "allow_cloud_knowledge",
        "tools_enabled",
        "planning_enabled",
        "harness_mode",
    ):
        metadata[key] = selected[key]
    if pin_reasoning_effort and "reasoning_effort" in changes:
        if selected["reasoning_effort"]:
            metadata["reasoning_effort_pinned"] = True
        else:
            metadata.pop("reasoning_effort_pinned", None)
    if backend == "provider":
        metadata["allow_subagents"] = selected["allow_subagents"]
        metadata["max_active_subagents"] = selected["max_active_subagents"]
    if selected["allow_subagents"] and (
        selected["subagent_provider_id"] or selected["subagent_harness_profile_id"]
    ):
        metadata["provider_subagent"] = {
            **(
                {"provider_profile_id": selected["subagent_provider_id"]}
                if selected["subagent_provider_id"]
                else {"harness_profile_id": selected["subagent_harness_profile_id"]}
            ),
            "model": selected["subagent_model"] or "",
            **(
                {"max_active": selected["max_active_subagents"]}
                if selected["max_active_subagents"] is not None
                else {}
            ),
            **(
                {"reasoning_effort": selected["subagent_reasoning_effort"]}
                if selected["subagent_reasoning_effort"] is not None
                else {}
            ),
        }
    else:
        metadata.pop("provider_subagent", None)
    profile = (
        session.harness_profile_id
        if session.backend == ChatBackend.HARNESS
        else session.provider_profile_id
    )
    if (selected["backend"], selected["profile_id"], selected["model"]) != (
        session.backend.value,
        profile,
        session.model,
    ):
        switcher = store.runtime_switch_service
        if switcher is None:
            raise ValueError(
                "initialize the chat service before changing a conversation's runtime"
            )
        return await switcher.select(
            session,
            metadata,
            switcher.binding(selected),
            expected_revision=expected_revision,
            preserve_selection=preserve_selection,
            chosen=PROVIDER_CHOICES & changes.keys(),
            confirmation_token=confirmation_token,
            reviewed=reviewed,
            accept_compaction=accept_compaction,
        )
    if {"backend", "profile_id", "model"} & changes.keys():
        # Choosing the runtime the chat already has withdraws a switch still
        # waiting for its turn to end (Butler mode's bulk Undo relies on this).
        metadata.pop("pending_runtime_switch", None)
    return await store.update(
        ChatSession,
        session.id,
        {"metadata": metadata},
        expected_revision=session.revision,
    )
