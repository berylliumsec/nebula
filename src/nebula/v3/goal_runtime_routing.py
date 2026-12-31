"""Stage-based runtime routing for Core-owned research goals.

A research goal's main agent may run on a different runtime at different
stages of its Work: a harness profile (for example a Claude login) while the
goal validates, a provider model while it does bulk work. The operator states
the routes in Core's service environment, never in prompt text:

* ``NEBULA_GOAL_RUNTIME_ROUTING_ENABLED`` (default off) is the master switch.
  Off, nothing here reads or changes a goal and the operator route and the
  Butler tool refuse.
* ``NEBULA_GOAL_RUNTIME_ROUTING`` is a JSON :class:`RoutingPolicy`: named
  routes (``stages`` matched case-insensitively against the goal chat's Work
  stage key or label, a ``main`` runtime, optional ``subagents`` and an
  optional rate-limit ``fallback`` route), an optional promotion rule (``N``
  independent-review send-backs move the goal to a route), and the
  ``projects`` (and optionally ``goals``) it applies to.

The environment holds it, like the other supervisor and reviewer settings,
because it names Core-wide runtime profiles, is set by the host operator, and
must not be widened by an agent; a stored setting would be writable through
the same tools it governs.

Rules (see docs/design/goal-runtime-routing.md):

* **Never silent, never by default.** Routing acts only on a goal it owns. A
  goal becomes owned when its current or already-pending Assistant settings
  already match the route (recorded as ``in_policy``), or by an explicit
  operator or Butler route action. A goal whose runtime differs from the
  policy is recorded as ``out_of_policy`` and left alone; an owned goal whose
  runtime someone changes by hand is released the same way.
* **Same code path.** A switch is ``update_chat_assistant_config`` (the
  ``PATCH /chat-sessions/{id}/assistant-config`` writer), keeping the goal's
  MCP selection, recorded on the goal chat and in the project's events with
  the old and new runtime and the reason.
* **Turn boundary.** Automatic routing is evaluated in
  ``RuntimeSwitchService.settle``, which every goal dispatch and
  continuation calls before it starts the goal's next turn. A busy chat is
  never switched: automatic routing records a deferred switch for the next
  boundary, and an explicit route records the existing waiting-for-idle
  pending switch.
* **Verified harness only.** A route to a harness profile whose Check/Test
  turn is not verified is refused.
* **Rate-limit fallback.** A harness goal turn that fails on a usage or rate
  limit runs again on its route's ``fallback`` runtime; the route is tried
  again after ``fallback_cooldown_seconds``.
* **Every listed account.** A goal whose account is spent moves to the same
  model on another account its stage lists before the ``fallback`` is used,
  and a goal on none of its stage's runtimes goes to the first ready one.
  Pins and named routes are never replaced.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .runtime_holds import routable
from .diagnostics import record_caught_exception, record_diagnostic
from .domain import (
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    Engagement,
    HarnessProfile,
    HarnessTurn,
    HarnessTurnOrigin,
    HarnessTurnStatus,
    ProviderProfile,
    RiskClass,
    utc_now,
)
from .storage import ConflictError, NebulaStore, NotFoundError, revise_latest
from .tools import AnalysisTool, IdempotencyBehavior, ToolSpec

ENABLED_ENV = "NEBULA_GOAL_RUNTIME_ROUTING_ENABLED"
CONFIG_ENV = "NEBULA_GOAL_RUNTIME_ROUTING"
ROUTING_KEY = "goal_runtime_routing"
"""Goal chat metadata: routing ownership, applied runtime, cooldown, events."""
TOOL_NAME = "nebula.supervisor.route_goal_runtime"
EVENT_TYPE = "goal.runtime_routing"
EVENT_LIMIT = 50
MAIN_MODEL_LIMIT = 20
DEFAULT_COOLDOWN_SECONDS = 900
FALLBACK_INSTRUCTION = (
    "The previous response stopped at a usage or rate limit on the validation "
    "runtime. Core moved this goal to its fallback runtime for this turn. "
    "Review the saved state and continue the goal."
)
ACCOUNT_INSTRUCTION = (
    "The previous response stopped at a usage or rate limit. Core moved this "
    "goal to another account with the same model. Review the saved state and "
    "continue the goal."
)
LIMITED_KEY = "limited_profiles"
"""Routing state: harness profiles this goal was limited on, until when."""
_TRUE = {"1", "true", "yes", "on"}
_LIVE_GOAL = {
    ChatGoalStatus.DRAFT,
    ChatGoalStatus.RUNNING,
    ChatGoalStatus.PAUSED,
    ChatGoalStatus.BLOCKED,
}
_RATE_LIMIT_REASONS = {"rate_limited", "quota_exhausted"}
_RATE_LIMIT_TEXT = re.compile(
    r"rate[\s_-]?limit|usage[\s_-]?limit|hit your limit|limit reached|"
    r"too many requests|\b429\b|quota",
    re.IGNORECASE,
)
_ROUTE_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"


class RoutingConfigError(ValueError):
    """The routing environment is set but cannot be used."""


class RoutingRefused(ValueError):
    """Core refuses this route for this goal."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RouteMain(_Strict):
    backend: Literal["provider", "harness"]
    provider_id: str | None = Field(default=None, min_length=1, max_length=200)
    harness_profile_id: str | None = Field(default=None, min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=100)
    # A harness route may name the cyber access program the model advertises
    # (Codex Daybreak); unset, a switch to another harness resets it.
    cyber_access_program: (
        Literal["standard", "daybreakBlue", "daybreakRed"] | None
    ) = None

    @model_validator(mode="after")
    def one_runtime(self) -> "RouteMain":
        if self.backend == "provider" and (
            not self.provider_id or self.harness_profile_id
        ):
            raise ValueError("a provider main runtime names provider_id only")
        if self.backend == "harness" and (
            not self.harness_profile_id or self.provider_id
        ):
            raise ValueError("a harness main runtime names harness_profile_id only")
        if self.backend == "provider" and self.reasoning_effort not in {
            None,
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
        }:
            raise ValueError("choose a provider reasoning_effort Nebula supports")
        if self.backend == "provider" and self.cyber_access_program is not None:
            raise ValueError("cyber_access_program applies to a harness runtime only")
        return self

    @property
    def profile_id(self) -> str:
        return str(self.harness_profile_id or self.provider_id)


class RouteSubagents(_Strict):
    provider_id: str | None = Field(default=None, min_length=1, max_length=200)
    harness_profile_id: str | None = Field(default=None, min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    reasoning_effort: (
        Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None
    ) = None
    # Only for goals that already allow subagents: the route sets where they
    # run but never turns subagents on (or off) for a goal.
    only_if_allowed: bool = False

    @model_validator(mode="after")
    def one_runtime(self) -> "RouteSubagents":
        if bool(self.provider_id) == bool(self.harness_profile_id):
            raise ValueError("subagents name one of provider_id or harness_profile_id")
        if self.provider_id and self.reasoning_effort == "max":
            raise ValueError("max subagent effort applies to a harness only")
        return self


class Route(_Strict):
    name: str = Field(pattern=_ROUTE_NAME)
    stages: list[str] = Field(default_factory=list, max_length=64)
    main: RouteMain
    # The bulk subagent tier: what start_subagent uses by default.
    subagents: RouteSubagents | None = None
    # The deep subagent tier for reasoning-heavy delegated work. It is read
    # when a subagent starts (``deep_subagent_runtime``), never compared or
    # switched like ``subagents``, so changing it moves no goal.
    deep_subagents: RouteSubagents | None = None
    fallback: str | None = Field(default=None, pattern=_ROUTE_NAME)
    # Other routes a goal of this route's stages may also run on. A goal on
    # any of them is in policy; one on none moves to this route (the first
    # choice). The Goal models setting lists them per stage row.
    alternatives: list[str] = Field(default_factory=list, max_length=15)
    fallback_cooldown_seconds: int = Field(
        default=DEFAULT_COOLDOWN_SECONDS, ge=0, le=86_400
    )


class Promotion(_Strict):
    review_rejections: int = Field(default=2, ge=1, le=20)
    route: str = Field(pattern=_ROUTE_NAME)


class RoutingPolicy(_Strict):
    # Goal models expands to one route per listed model and fallback: up to 65
    # rows of 16 models and a fallback each.
    routes: list[Route] = Field(min_length=1, max_length=1_200)
    promotion: Promotion | None = None
    projects: list[str] = Field(min_length=1, max_length=200)
    goals: list[str] = Field(default_factory=list, max_length=500)
    # The route for a goal whose stage no route lists (or that has none).
    default_route: str | None = Field(default=None, pattern=_ROUTE_NAME)
    # Own every goal in scope that is not pinned (released), instead of only
    # goals already on their route; a goal changed by hand is then pinned.
    # The operator's Goal models setting (butler_goal_models.py) sets it.
    adopt: bool = False
    # Also compare effort and cyber access, so a goal on the right model with
    # another effort is brought to the route's effort.
    strict: bool = False

    @model_validator(mode="after")
    def consistent(self) -> "RoutingPolicy":
        names = [route.name for route in self.routes]
        if len(names) != len(set(names)):
            raise ValueError("route names must be unique")
        seen: dict[str, str] = {}
        for route in self.routes:
            for stage in route.stages:
                folded = " ".join(stage.split()).casefold()
                if not folded:
                    raise ValueError("a route stage cannot be empty")
                if folded in seen and seen[folded] != route.name:
                    raise ValueError(f"stage {stage!r} is in two routes")
                seen[folded] = route.name
            if route.fallback is not None and (
                route.fallback not in names or route.fallback == route.name
            ):
                raise ValueError(f"route {route.name} names an unknown fallback")
            for other in route.alternatives:
                if other not in names or other == route.name:
                    raise ValueError(
                        f"route {route.name} names an unknown alternative {other}"
                    )
        if self.promotion is not None and self.promotion.route not in names:
            raise ValueError("the promotion rule names an unknown route")
        if self.default_route is not None and self.default_route not in names:
            raise ValueError("default_route names an unknown route")
        return self

    def route(self, name: str | None) -> Route | None:
        return next((item for item in self.routes if item.name == name), None)

    def route_for_stage(self, *values: str | None) -> Route | None:
        wanted = {" ".join(v.split()).casefold() for v in values if v and v.strip()}
        for route in self.routes:
            if wanted & {" ".join(s.split()).casefold() for s in route.stages}:
                return route
        return None

    def default(self) -> Route | None:
        return self.route(self.default_route)

    def group(self, route: Route) -> list[Route]:
        """The route and its alternatives, first choice first."""

        return [route, *(r for n in route.alternatives if (r := self.route(n)))]

    def matching(
        self,
        route: Route,
        signature: Mapping[str, Any],
        config: Mapping[str, Any] | None = None,
        *,
        main_only: bool = False,
    ) -> Route | None:
        """The route of ``route``'s group the runtime is already on, if any.

        ``main_only`` ignores subagents: a goal someone moved to one of the
        stage's models keeps the subagents they chose.
        """

        def on(item: Route) -> bool:
            if main_only:
                item = item.model_copy(update={"subagents": None})
                signature_ = {**signature, "subagent": None}
                return matches_route(signature_, item, config, strict=self.strict)
            return matches_route(signature, item, config, strict=self.strict)

        return next((item for item in self.group(route) if on(item)), None)

    def in_scope(self, project: Engagement, session_id: str, goal_id: str) -> bool:
        projects = set(self.projects)
        if "*" not in projects and not ({project.id, project.name} & projects):
            return False
        return not self.goals or bool({session_id, goal_id} & set(self.goals))


_POLICY_CACHE: dict[str, RoutingPolicy] = {}


def load_routing_policy(
    environ: Mapping[str, str] | None = None,
) -> RoutingPolicy | None:
    """The policy, or ``None`` while the master switch is off."""

    env = os.environ if environ is None else environ
    if str(env.get(ENABLED_ENV, "")).strip().lower() not in _TRUE:
        return None
    raw = str(env.get(CONFIG_ENV, "")).strip()
    if not raw:
        raise RoutingConfigError(f"{ENABLED_ENV} is on but {CONFIG_ENV} is not set")
    cached = _POLICY_CACHE.get(raw)
    if cached is not None:
        return cached
    try:
        policy = RoutingPolicy.model_validate(json.loads(raw))
    except (ValueError, ValidationError) as exc:
        raise RoutingConfigError(f"{CONFIG_ENV} is invalid: {exc}"[:2_000]) from exc
    _POLICY_CACHE.clear()
    _POLICY_CACHE[raw] = policy
    return policy


async def active_policy(
    store: NebulaStore, environ: Mapping[str, str] | None = None
) -> RoutingPolicy | None:
    """The policy routing follows now.

    The service environment's policy wins while its master switch is on;
    otherwise the operator's Goal models setting, as Butler's latest check-in
    applied it (``butler_goal_models.applied_policy``). ``None`` routes
    nothing. Raises ``RoutingConfigError`` for an invalid environment policy.
    """

    policy = load_routing_policy(environ)
    if policy is not None:
        return policy
    from .butler_goal_models import applied_policy

    return await applied_policy(store)


# --------------------------------------------------------------------------
# Runtime signatures
# --------------------------------------------------------------------------


def config_signature(config: Mapping[str, Any]) -> dict[str, Any]:
    """The runtime identity of an Assistant settings selection."""

    subagent: dict[str, Any] | None = None
    if config.get("allow_subagents") and (
        config.get("subagent_provider_id") or config.get("subagent_harness_profile_id")
    ):
        provider = config.get("subagent_provider_id")
        subagent = {
            "kind": "provider" if provider else "harness",
            "id": provider or config.get("subagent_harness_profile_id"),
            "model": config.get("subagent_model"),
        }
    return {
        "backend": config.get("backend"),
        "profile_id": config.get("profile_id"),
        "model": config.get("model"),
        "subagent": subagent,
    }


def _route_subagent(route: Route) -> dict[str, Any] | None:
    if route.subagents is None:
        return None
    return {
        "kind": "provider" if route.subagents.provider_id else "harness",
        "id": route.subagents.provider_id or route.subagents.harness_profile_id,
        "model": route.subagents.model,
    }


def target_signature(route: Route, current: Mapping[str, Any]) -> dict[str, Any]:
    """The signature the route leaves: unrouted subagents keep their choice."""

    subagent = _route_subagent(route)
    if route.subagents is None:
        subagent = None if route.main.backend == "harness" else current["subagent"]
    elif route.subagents.only_if_allowed and current.get("subagent") is None:
        subagent = None
    return {
        "backend": route.main.backend,
        "profile_id": route.main.profile_id,
        "model": route.main.model,
        "subagent": subagent,
    }


def matches_route(
    signature: Mapping[str, Any],
    route: Route,
    config: Mapping[str, Any] | None = None,
    *,
    strict: bool = False,
) -> bool:
    """Whether a runtime already is this route.

    Efforts and cyber access are compared only for a ``strict`` policy, from
    the Assistant settings ``config``.
    """

    if strict and config is not None and not _settings_match(config, route):
        return False
    if (
        signature.get("backend"),
        signature.get("profile_id"),
        signature.get("model"),
    ) != (
        route.main.backend,
        route.main.profile_id,
        route.main.model,
    ):
        return False
    if route.subagents is None:
        return True
    if route.subagents.only_if_allowed and signature.get("subagent") is None:
        return True
    return signature.get("subagent") == _route_subagent(route)


PINNED_EFFORT_KEY = "reasoning_effort_pinned"


def _effort_pinned(config: Mapping[str, Any], backend: str) -> bool:
    """Butler chose this provider goal's effort for its task; routing keeps it."""

    return backend == "provider" and config.get(PINNED_EFFORT_KEY) is True


def _with_pin(config: dict[str, Any], session: ChatSession) -> dict[str, Any]:
    if session.metadata.get(PINNED_EFFORT_KEY) is True:
        return {**config, PINNED_EFFORT_KEY: True}
    return config


def _settings_match(config: Mapping[str, Any], route: Route) -> bool:
    main = route.main
    field = (
        "harness_reasoning_effort" if main.backend == "harness" else "reasoning_effort"
    )
    if (
        main.reasoning_effort is not None
        and not _effort_pinned(config, main.backend)
        and config.get(field) != main.reasoning_effort
    ):
        return False
    return main.cyber_access_program is None or (
        config.get("harness_cyber_access_program") == main.cyber_access_program
    )


def describe(signature: Mapping[str, Any] | None) -> str:
    if not signature:
        return "unknown"
    text = f"{signature.get('backend')}:{signature.get('profile_id')}/{signature.get('model')}"
    sub = signature.get("subagent")
    if isinstance(sub, dict):
        text += f" + subagents {sub.get('kind')}:{sub.get('id')}/{sub.get('model')}"
    return text[:200]


async def effective_config(
    store: NebulaStore, session: ChatSession
) -> tuple[dict[str, Any], str]:
    """The settings the next turn uses: an already-pending switch, else current.

    The second value is ``none``, ``waiting`` (a waiting-for-idle switch is
    queued; its target is returned) or ``needs_review``.
    """

    from .chat_assistant_config import chat_assistant_config
    from .runtime_switching import RuntimeSwitchService

    pending = session.metadata.get("pending_runtime_switch")
    if isinstance(pending, dict) and pending.get("status") == "needs_review":
        config = await chat_assistant_config(store, session, butler_default=False)
        return _with_pin(config, session), "needs_review"
    if isinstance(pending, dict) and pending.get("status") == "waiting_for_idle":
        try:
            metadata = RuntimeSwitchService.pending_metadata(session, pending)
            binding = pending["binding"]
            backend = ChatBackend(binding["backend"])
            target = session.model_copy(
                update={
                    "backend": backend,
                    "harness_profile_id": binding.get("harness_profile_id"),
                    "provider_profile_id": binding.get("provider_profile_id"),
                    "harness_session_id": None,
                    "model": binding.get("model"),
                    "metadata": metadata,
                }
            )
            config = await chat_assistant_config(store, target, butler_default=False)
            return _with_pin(config, session), "waiting"
        except (KeyError, TypeError, ValueError):
            # diagnostic-expected: an unreadable pending switch is reviewed by
            # its own writer; routing reads it as needing review.
            config = await chat_assistant_config(store, session, butler_default=False)
            return _with_pin(config, session), "needs_review"
    config = await chat_assistant_config(store, session, butler_default=False)
    return _with_pin(config, session), "none"


# --------------------------------------------------------------------------
# Stage, promotion and desired route
# --------------------------------------------------------------------------


async def goal_stage(store: NebulaStore, session: ChatSession) -> dict[str, Any] | None:
    """The goal chat's Work stage, read as the Butler board reads it."""

    from .chat_work_stage import work_stages_for_chats

    async with store.database.session() as database:
        stages = await work_stages_for_chats(
            database, [session.id], [session.engagement_id]
        )
    return stages.get(session.id)


def review_rejections(goal: ChatGoal) -> int:
    """Independent-review send-backs (REJECT, NOT_READY) recorded on the goal."""

    from .butler_independent_review import (
        REVIEW_HISTORY_KEY,
        REVIEW_KEY,
        SEND_BACK_VERDICTS,
    )

    history = goal.metadata.get(REVIEW_HISTORY_KEY)
    records = (
        [item for item in history if isinstance(item, dict)]
        if isinstance(history, list)
        else []
    )
    if not records and isinstance(goal.metadata.get(REVIEW_KEY), dict):
        records = [goal.metadata[REVIEW_KEY]]
    return sum(1 for item in records if item.get("verdict") in SEND_BACK_VERDICTS)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:  # diagnostic-expected: a malformed cooldown is ignored
        return None


async def desired_route(
    store: NebulaStore,
    policy: RoutingPolicy,
    session: ChatSession,
    goal: ChatGoal,
    state: Mapping[str, Any],
    now: datetime,
) -> tuple[Route | None, str]:
    """The route for the goal's next turn and why; ``None`` keeps the runtime."""

    route: Route | None = None
    reason = ""
    override = policy.route(state.get("override"))
    if override is not None:
        route, reason = override, f"operator route {override.name}"
    if route is None and policy.promotion is not None:
        count = review_rejections(goal)
        if count >= policy.promotion.review_rejections:
            route = policy.route(policy.promotion.route)
            reason = f"{count} independent review send-backs"
    if route is None:
        stage = await goal_stage(store, session)
        if stage is not None:
            route = policy.route_for_stage(stage.get("key"), stage.get("label"))
            if route is not None:
                reason = f"Work stage {stage.get('label') or stage.get('key')}"
        if route is None and policy.default() is not None:
            route = policy.default()
            reason = (
                f"Work stage {stage.get('label') or stage.get('key')} uses the default"
                if stage is not None
                else "no Work stage; the default"
            )
    cooldown = state.get("cooldown")
    if route is not None and isinstance(cooldown, dict):
        until = _parse_time(cooldown.get("until"))
        fallback = policy.route(route.fallback)
        if (
            cooldown.get("route") in {item.name for item in policy.group(route)}
            and until is not None
            and until > now
            and fallback is not None
        ):
            return fallback, (
                f"{reason}; {route.name} is cooling down after a rate limit "
                f"until {until.isoformat()}"
            )
    return route, reason


# --------------------------------------------------------------------------
# Readiness, state and events
# --------------------------------------------------------------------------


def _harness_ready(
    profile: HarnessProfile, model: str, *, rate_limited: bool = False
) -> str | None:
    caps = profile.capabilities
    if not routable(profile):
        return f"harness profile {profile.id} is disabled"
    if caps.models and model not in caps.models:
        return f"harness profile {profile.id} does not advertise {model}"
    # A goal turn that stopped at a usage or rate limit marks the profile's
    # last turn failed; that does not undo its Check/Test, and the fallback
    # cooldown exists to try the harness again.
    limited = rate_limited and caps.turn_state == "failed"
    if (
        caps.turn_state != "verified" and not limited
    ) or caps.authentication_state == "failed":
        return (
            f"harness profile {profile.id} has no verified Check/Test turn "
            f"(turn {caps.turn_state}, sign-in {caps.authentication_state}); "
            "run Check and Test turn on it first"
        )
    return None


async def account_spent(
    store: NebulaStore, profile_id: str, now: datetime | None = None
) -> bool:
    """Whether a harness account's last turn hit a limit that still holds.

    Only a turn makes a profile verified again, so a spent account is offered
    once more after its reported window resets; otherwise nothing would try it.
    """

    from .harness_quota_observations import reported_quota

    try:
        profile = await store.get(HarnessProfile, profile_id)
    except NotFoundError:  # diagnostic-expected: readiness reports a missing profile
        return False
    caps = profile.capabilities
    reason = caps.last_turn_failure_reason
    if caps.turn_state != "failed" or reason not in _RATE_LIMIT_REASONS:
        return False
    quota = await reported_quota(store, profile_id, now=now)
    if any(item.remaining_percent <= 0 for item in quota.snapshots):
        return True
    # A short rate limit passes by itself; spent quota needs a seen reset.
    return reason == "quota_exhausted" and not quota.reset_windows


def _limited_profiles(state: Mapping[str, Any], now: datetime) -> dict[str, str]:
    """Profiles this goal was limited on recently: no move goes back to one."""

    saved = state.get(LIMITED_KEY)
    return {
        key: value
        for key, value in (saved if isinstance(saved, dict) else {}).items()
        if (until := _parse_time(value)) is not None and until > now
    }


async def _first_ready(
    store: NebulaStore,
    routes: list[Route],
    state: Mapping[str, Any],
    now: datetime,
) -> Route | None:
    """The first of ``routes`` that can run a turn now."""

    limited = _limited_profiles(state, now)
    for item in routes:
        if item.main.backend == "harness" and item.main.profile_id in limited:
            continue
        try:
            await check_route_ready(store, item, now=now)
        except RoutingRefused:  # diagnostic-expected: the next listed runtime is tried
            continue
        return item
    return None


def _other_accounts(policy: RoutingPolicy, group: Route, current: Route) -> list[Route]:
    """The stage's routes with ``current``'s model on another harness account."""

    return [
        item
        for item in policy.group(group)
        if item.main.backend == "harness"
        and item.main.model == current.main.model
        and item.main.profile_id != current.main.profile_id
    ]


async def _leave_spent_account(
    store: NebulaStore,
    policy: RoutingPolicy,
    group: Route,
    current: Route,
    state: Mapping[str, Any],
    now: datetime,
) -> Route | None:
    """Where a goal on a spent account goes, or ``None`` to stay."""

    if current.main.backend != "harness" or not await account_spent(
        store, current.main.profile_id, now
    ):
        return None
    return await _first_ready(store, _other_accounts(policy, group, current), state, now)


async def _choose_route(
    store: NebulaStore,
    policy: RoutingPolicy,
    group: Route,
    signature: Mapping[str, Any],
    current: Mapping[str, Any],
    state: Mapping[str, Any],
    now: datetime,
) -> Route:
    """The route of ``group`` for a goal that matches none of it exactly.

    A goal whose main runtime is listed keeps that account (only its subagents
    differ) unless the account is spent. Otherwise the first ready route wins;
    when none is ready the first is returned and its refusal is reported.
    """

    near = policy.matching(group, signature, current, main_only=True)
    if near is not None:
        if near.main.backend != "harness" or not await account_spent(
            store, near.main.profile_id, now
        ):
            return near
        other = await _leave_spent_account(store, policy, group, near, state, now)
        if other is not None:
            return other
    return await _first_ready(store, policy.group(group), state, now) or group


async def check_route_ready(
    store: NebulaStore,
    route: Route,
    *,
    state: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    """Refuse a route to an unverified harness or a disabled provider.

    ``state`` is the goal's routing state: a route this goal left on a rate
    limit may be retried although that failure marked the profile's turn.
    """

    cooldown = (state or {}).get("cooldown")
    rate_limited = isinstance(cooldown, dict) and cooldown.get("route") == route.name

    targets: list[tuple[str, str, str]] = [
        (route.main.backend, route.main.profile_id, route.main.model)
    ]
    if route.subagents is not None:
        sub = route.subagents
        targets.append(
            (
                "provider" if sub.provider_id else "harness",
                str(sub.provider_id or sub.harness_profile_id),
                sub.model,
            )
        )
    for backend, profile_id, model in targets:
        try:
            if backend == "harness":
                profile = await store.get(HarnessProfile, profile_id)
                limit_over = (
                    profile.capabilities.last_turn_failure_reason in _RATE_LIMIT_REASONS
                    and not await account_spent(store, profile_id, now)
                )
                problem = _harness_ready(
                    profile,
                    model,
                    rate_limited=limit_over
                    or (rate_limited and profile_id == route.main.profile_id),
                )
            else:
                provider = await store.get(ProviderProfile, profile_id)
                problem = (
                    None
                    if routable(provider)
                    and (
                        not provider.model_allowlist
                        or model in provider.model_allowlist
                    )
                    else f"provider {profile_id} is disabled or does not allow {model}"
                )
        except NotFoundError as exc:
            raise RoutingRefused(
                f"route {route.name} names a missing {backend} profile {profile_id}"
            ) from exc
        if problem:
            raise RoutingRefused(f"route {route.name}: {problem}")


async def _record(
    store: NebulaStore,
    session: ChatSession,
    goal: ChatGoal | None,
    update: Callable[[dict[str, Any]], dict[str, Any] | None],
    event: dict[str, Any] | None,
) -> ChatSession:
    """Save routing state on the goal chat, and mirror an event to the project."""

    entry: dict[str, Any] | None = None
    if event is not None:
        entry = {"id": uuid4().hex, "at": utc_now().isoformat(), **event}

    def plan(latest: ChatSession) -> dict[str, Any] | None:
        state = dict(latest.metadata.get(ROUTING_KEY) or {})
        changed = update(state)
        if changed is None and entry is None:
            return None
        state = changed if changed is not None else state
        if entry is not None:
            state["events"] = [*(state.get("events") or []), entry][-EVENT_LIMIT:]
        return {"metadata": {**latest.metadata, ROUTING_KEY: state}}

    saved = await revise_latest(store, ChatSession, session.id, plan)
    if entry is not None:
        record_diagnostic(
            "info",
            "chat",
            "chat.goal.runtime_routing",
            f"Goal runtime routing {entry.get('action')}: {entry.get('reason')}"[:500],
            session_id=session.id,
        )
        try:
            await _project_event(store, session, goal, entry)
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.goal.runtime_routing_event_failed",
                "A goal runtime routing event could not be added to the project events.",
                exc,
                stage="goal-runtime-routing",
            )
    return saved


async def _project_event(
    store: NebulaStore,
    session: ChatSession,
    goal: ChatGoal | None,
    entry: dict[str, Any],
) -> None:
    from .butler_oversight import ButlerEventPayload, _append_project_event

    metrics: dict[str, str | int | float | bool | None] = {
        key: str(entry[key])[:200]
        for key in ("action", "route", "from", "to", "actor", "status")
        if entry.get(key) is not None
    }
    async with store.transaction() as transaction:
        await _append_project_event(
            transaction,
            engagement_id=session.engagement_id,
            event_type=EVENT_TYPE,
            payload=ButlerEventPayload(
                project_id=session.engagement_id,
                goal_id=goal.id if goal is not None else None,
                session_id=session.id,
                source="core",
                actor_role="core",
                summary=(
                    f"Goal runtime {entry.get('action')}: {entry.get('reason') or ''}"
                )[:500],
                metrics=metrics,
                verification_state="core_observed",
            ),
            idempotency_key=f"goal-runtime-routing:{entry['id']}",
            now=utc_now(),
        )


def _with_main_model(state: dict[str, Any], *models: str | None) -> list[str]:
    known = [str(item) for item in state.get("main_models") or []]
    for model in models:
        if model and model not in known:
            known.append(model)
    return known[-MAIN_MODEL_LIMIT:]


def _workspace_resolver(store: NebulaStore) -> Any:
    switcher = store.runtime_switch_service
    chat = getattr(switcher, "chat", None)
    return getattr(chat, "workspace_resolver", None)


def route_patch(route: Route, current: Mapping[str, Any]) -> Any:
    """The Assistant settings change that selects this route, MCPs kept."""

    from .chat_assistant_config import ChatAssistantConfigPatch

    values: dict[str, Any] = {
        "backend": route.main.backend,
        "profile_id": route.main.profile_id,
        "model": route.main.model,
        # The goal's MCP selection is the operator's; a route never drops it.
        "mcp_server_ids": list(current.get("mcp_server_ids") or []),
    }
    if route.main.backend == "harness":
        values["harness_reasoning_effort"] = route.main.reasoning_effort
        if (current.get("backend"), current.get("profile_id")) != (
            "harness",
            route.main.profile_id,
        ):
            values.update(
                harness_service_tier=None,
                harness_mode=None,
                harness_cyber_access_program="automatic",
            )
        if route.main.cyber_access_program is not None:
            values["harness_cyber_access_program"] = route.main.cyber_access_program
    elif route.main.reasoning_effort is not None and not _effort_pinned(
        current, "provider"
    ):
        values["reasoning_effort"] = route.main.reasoning_effort
    if (
        route.subagents is not None
        and route.subagents.only_if_allowed
        and not current.get("allow_subagents")
    ):
        # The goal does not delegate: the route leaves that choice alone.
        values["allow_subagents"] = False
    elif route.subagents is not None:
        sub = route.subagents
        values.update(
            allow_subagents=True,
            subagent_model=sub.model,
            subagent_reasoning_effort=sub.reasoning_effort,
            **(
                {"subagent_provider_id": sub.provider_id}
                if sub.provider_id
                else {"subagent_harness_profile_id": sub.harness_profile_id}
            ),
        )
    elif route.main.backend == "harness":
        values["allow_subagents"] = False
    return ChatAssistantConfigPatch(**values)


async def _switch(
    store: NebulaStore,
    session: ChatSession,
    goal: ChatGoal,
    route: Route,
    current: Mapping[str, Any],
    *,
    reason: str,
    actor: str,
    action: str,
    extra_state: Mapping[str, Any] | None = None,
    accept_compaction: bool = False,
) -> ChatSession:
    """Record the intended runtime, then apply it through the settings writer.

    ``accept_compaction`` confirms a context compaction the switch needs; the
    operator's Goal models setting (an adopting policy) authorizes it.
    """

    from .chat_assistant_config import update_chat_assistant_config

    before = config_signature(current)
    target = target_signature(route, before)
    previous = session.metadata.get(ROUTING_KEY) or {}

    def mark(state: dict[str, Any]) -> dict[str, Any]:
        state.update(
            owned=True,
            applied=target,
            route=route.name,
            status="switching",
            deferred=None,
            main_models=_with_main_model(state, before["model"], route.main.model),
            **(extra_state or {}),
        )
        return state

    session = await _record(store, session, goal, mark, None)
    try:
        saved = await update_chat_assistant_config(
            store,
            session,
            route_patch(route, current),
            expected_revision=session.revision,
            workspace_resolver=_workspace_resolver(store),
            preserve_selection=True,
            accept_compaction=accept_compaction,
        )
    except Exception as exc:
        record_caught_exception(
            "chat",
            "chat.goal.runtime_routing_switch_failed",
            "A goal runtime route could not be applied.",
            exc,
            stage="goal-runtime-routing",
        )

        def revert(state: dict[str, Any]) -> dict[str, Any]:
            state.update(
                applied=previous.get("applied") or before,
                route=previous.get("route"),
                status="switch_failed",
            )
            return state

        await _record(
            store,
            session,
            goal,
            revert,
            {
                "action": "switch_failed",
                "route": route.name,
                "from": describe(before),
                "to": describe(target),
                "reason": f"{reason}: {exc}"[:500],
                "actor": actor,
            },
        )
        raise
    status = "pending" if saved.metadata.get("pending_runtime_switch") else "routed"

    def done(state: dict[str, Any]) -> dict[str, Any]:
        state["status"] = status
        return state

    return await _record(
        store,
        saved,
        goal,
        done,
        {
            "action": action,
            "route": route.name,
            "from": describe(before),
            "to": describe(target),
            "old_runtime": before,
            "new_runtime": target,
            "status": status,
            "reason": reason[:500],
            "actor": actor,
        },
    )


async def _goal_for(store: NebulaStore, session: ChatSession) -> ChatGoal | None:
    from .chat_goals import ChatGoalService

    try:
        return await ChatGoalService(store).get(session.id)
    except NotFoundError:  # diagnostic-expected: an ordinary chat has no goal
        return None


PIN_REFUSAL = (
    "This goal is pinned to its runtime in Settings → Automation → Goal models, "
    "so quota and credit moves leave its model, effort and subagent runtime "
    "alone. Only when the operator asks: unpin it with "
    "nebula.supervisor.route_goal_runtime route auto, change it, then pin it "
    "again with route release."
)


PINNED_DEEP_KEY = "pinned_deep_subagents"


def subagent_setting(sub: RouteSubagents | None) -> dict[str, Any] | None:
    """A route's subagent runtime in the chat's ``provider_subagent`` shape."""

    if sub is None:
        return None
    return {
        **(
            {"provider_profile_id": sub.provider_id}
            if sub.provider_id
            else {"harness_profile_id": sub.harness_profile_id}
        ),
        "model": sub.model,
        **({"reasoning_effort": sub.reasoning_effort} if sub.reasoning_effort else {}),
    }


async def deep_subagent_runtime(
    store: NebulaStore, session: ChatSession
) -> tuple[dict[str, Any] | None, str]:
    """The deep subagent tier for a delegation from ``session``, and its source.

    Subagents of a subagent use the deep tier of the goal at the root. A goal
    pinned to its runtime keeps the deep tier it had when it was pinned; a
    goal pinned before tiers existed, and every unpinned goal, uses the deep
    tier of the route it follows now (its Work stage's Goal models row, or
    Any stage). ``None`` means no deep tier: the caller uses the bulk tier.
    """

    root = session
    for _ in range(8):
        if not root.parent_session_id or not root.metadata.get("subagent_id"):
            break
        try:
            root = await store.get(ChatSession, root.parent_session_id)
        except NotFoundError:  # diagnostic-expected: the parent conversation is gone
            return None, "the delegating goal is gone"
    goal = await _goal_for(store, root)
    if goal is None:
        return None, "this conversation is not a goal"
    state = root.metadata.get(ROUTING_KEY) or {}
    if runtime_pinned(state) and PINNED_DEEP_KEY in state:
        setting = state.get(PINNED_DEEP_KEY)
        return (setting if isinstance(setting, dict) else None), "kept by the goal's pin"
    try:
        policy = await active_policy(store)
    except RoutingConfigError:  # diagnostic-expected: an invalid env policy routes nothing
        return None, "the goal routing policy is invalid"
    if policy is None:
        return None, "no Goal models are applied"
    project = await store.get(Engagement, root.engagement_id)
    if not policy.in_scope(project, root.id, goal.id):
        return None, "this goal is outside the routing policy"
    route, _reason = await desired_route(
        store, policy, root, goal, state, utc_now()
    )
    if route is None or route.deep_subagents is None:
        return None, "the goal's Goal models row has no deep tier"
    return subagent_setting(route.deep_subagents), f"route {route.name}"


def runtime_pinned(state: Mapping[str, Any] | None) -> bool:
    """Whether the goal is pinned to its runtime (Goal models → Pin).

    The operator pins with Pin in Goal models; Butler pins with the route tool's
    ``release`` when the operator asks. A pinned goal keeps its main and
    subagent runtime and efforts: Butler's settings changes, Goal models
    routing, harness failover and goal handoff leave it alone until it is
    unpinned (route ``auto``). A hand move off the stage's models
    (``release_kind: "hand"``) is not a pin: routing waits, Butler may move it.
    """

    return (
        isinstance(state, Mapping)
        and state.get("released") is True
        and state.get("release_kind") in {"operator", "butler"}
    )


def pinned_by(state: Mapping[str, Any] | None) -> str | None:
    """``operator`` or ``butler`` for a pinned goal, else ``None``."""

    if not runtime_pinned(state):
        return None
    assert state is not None
    by = state.get("released_by")
    if by in {"operator", "butler"}:
        return by
    for event in reversed(state.get("events") or []):
        if isinstance(event, Mapping) and event.get("action") == "released":
            return "operator" if event.get("actor") == "operator" else "butler"
    return "operator"


def runtime_locked(session: ChatSession) -> bool:
    return runtime_pinned(session.metadata.get(ROUTING_KEY))


def _routable(session: ChatSession) -> bool:
    metadata = session.metadata
    return not (
        metadata.get("control_assistant") is True
        or session.parent_session_id
        or metadata.get("side_chat")
        or metadata.get("temporary_assistant")
        or metadata.get("archived_at")
    )


# --------------------------------------------------------------------------
# Automatic evaluation at a turn boundary
# --------------------------------------------------------------------------


async def evaluate_goal_runtime_route(
    store: NebulaStore,
    session_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Bring an owned goal to its route before its next turn starts."""

    result = await _evaluate_once(store, session_id, environ=environ, now=now)
    if result is not None and result["outcome"] == "in_policy":
        session = await store.get(ChatSession, session_id)
        if session.harness_profile_id and await account_spent(
            store, session.harness_profile_id, now
        ):
            # Just adopted or unpinned on a spent account: move it before the
            # turn instead of failing the turn first.
            result = await _evaluate_once(store, session_id, environ=environ, now=now)
    return result


async def _evaluate_once(
    store: NebulaStore,
    session_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Bring an owned goal to its route before its next turn starts.

    Returns what was decided, or ``None`` when routing does not apply.
    """

    session = await store.get(ChatSession, session_id)
    if not _routable(session):
        return None
    try:
        policy = await active_policy(store, environ)
    except RoutingConfigError as exc:
        record_caught_exception(
            "chat",
            "chat.goal.runtime_routing_config_invalid",
            "Goal runtime routing is on but its configuration is invalid; no goal is routed.",
            exc,
            stage="goal-runtime-routing",
        )
        return None
    if policy is None:
        return None
    goal = await _goal_for(store, session)
    if goal is None or goal.status not in _LIVE_GOAL:
        return None
    project = await store.get(Engagement, session.engagement_id)
    if not policy.in_scope(project, session.id, goal.id):
        return None
    state = dict(session.metadata.get(ROUTING_KEY) or {})
    if state.get("released") and state.get("release_kind") != "hand":
        return {"outcome": "released"}
    now = now or utc_now()
    current, pending = await effective_config(store, session)
    signature = config_signature(current)
    if state.get("released"):
        # A goal moved off its stage's models (by Butler for capacity, or by
        # hand) is pinned there; once it is back on one of them it follows
        # the setting again.
        route, _reason = await desired_route(store, policy, session, goal, state, now)
        back = (
            policy.matching(route, signature, current, main_only=True) if route else None
        )
        if pending == "needs_review" or back is None:
            return {"outcome": "released"}

        def unpin(updated: dict[str, Any]) -> dict[str, Any]:
            updated.update(
                owned=True,
                released=False,
                release_kind=None,
                applied=signature,
                route=back.name,
                status="in_policy",
                deferred=None,
            )
            return updated

        await _record(
            store,
            session,
            goal,
            unpin,
            {
                "action": "unpinned",
                "route": back.name,
                "to": describe(signature),
                "reason": "the goal is back on one of its stage's models",
                "actor": "core",
            },
        )
        return {"outcome": "in_policy", "route": back.name}
    if pending == "needs_review":
        return await _note_status(
            store,
            session,
            goal,
            state,
            "pending_review",
            None,
            signature,
            "a pending runtime switch needs operator review",
        )
    route, reason = await desired_route(store, policy, session, goal, state, now)
    owned = state.get("owned") is True
    applied = state.get("applied")
    matched = policy.matching(route, signature, current) if route else None
    if matched is None and route and policy.adopt and owned and applied == signature:
        # Core already accepted this runtime (a move between the stage's
        # models keeps the subagents chosen with it).
        matched = policy.matching(route, signature, current, main_only=True)
    moved = (
        policy.matching(route, signature, current, main_only=True)
        if route and policy.adopt and owned and isinstance(applied, dict) and signature != applied
        else None
    )
    if moved is not None:
        matched = moved
        # Moved to another of the stage's models (Butler balancing quota or
        # credits): still in policy, and nothing is pinned.
        def follow(updated: dict[str, Any]) -> dict[str, Any]:
            updated.update(
                applied=signature, route=matched.name, status="in_policy", deferred=None
            )
            return updated

        await _record(
            store,
            session,
            goal,
            follow,
            {
                "action": "in_policy",
                "route": matched.name,
                "from": describe(applied),
                "to": describe(signature),
                "reason": "moved to another of its stage's models",
                "actor": "core",
            },
        )
        return {"outcome": "in_policy", "route": matched.name}
    if owned and isinstance(applied, dict) and signature != applied:
        # Someone changed the runtime by hand: theirs wins until an explicit
        # route action takes the goal back. Under an adopting policy the goal
        # is pinned, so routing does not take it straight back.
        def release(updated: dict[str, Any]) -> dict[str, Any]:
            updated.update(owned=False, status="out_of_policy", applied=None)
            if policy.adopt:
                updated.update(released=True, release_kind="hand", status="released")
            return updated

        await _record(
            store,
            session,
            goal,
            release,
            {
                "action": "out_of_policy",
                "route": route.name if route else None,
                "from": describe(applied),
                "to": describe(signature),
                "reason": (
                    "the runtime was changed off its stage's models; the goal is "
                    "pinned to it until it returns to one of them or is unpinned"
                    if policy.adopt
                    else "the runtime was changed outside routing; routing leaves it "
                    "until an operator or Butler route action"
                ),
                "actor": "core",
            },
        )
        return {"outcome": "out_of_policy", "runtime": signature}
    if route is None:
        return {"outcome": "no_route"}
    if not owned:
        if matched is not None:
            return await _adopt(store, session, goal, matched, signature, reason)
        if policy.adopt:
            # The operator's Goal models setting owns every unpinned goal.
            owned = True
        else:
            return await _note_status(
                store,
                session,
                goal,
                state,
                "out_of_policy",
                route,
                signature,
                f"{reason} selects {route.name}, but the goal's runtime "
                f"{describe(signature)} was chosen outside routing; it is left as is",
            )
    override = policy.route(state.get("override"))
    if matched is not None and override is None:
        other = await _leave_spent_account(store, policy, route, matched, state, now)
        if other is not None:
            reason = f"{reason}; {matched.name} is out of usage"
            route, matched = other, None
    elif matched is None and override is None:
        route = await _choose_route(
            store, policy, route, signature, current, state, now
        )
    if matched is not None:
        route = matched
        if state.get("route") != route.name or state.get("status") not in {
            "routed",
            "in_policy",
            "pending",
        }:

            def settle(updated: dict[str, Any]) -> dict[str, Any]:
                updated.update(route=route.name, status="in_policy", deferred=None)
                return updated

            await _record(store, session, goal, settle, None)
        return {"outcome": "in_policy", "route": route.name}
    try:
        await check_route_ready(store, route, state=state)
    except (
        RoutingRefused
    ) as exc:  # diagnostic-expected: recorded on the goal as refused
        return await _note_status(
            store, session, goal, state, "refused", route, signature, str(exc)
        )
    switcher = store.runtime_switch_service
    busy = await switcher.reason(session) if switcher is not None else None
    if busy:
        # Never switch under a running turn: the next boundary applies it.
        if (state.get("deferred") or {}).get("route") != route.name:

            def defer(updated: dict[str, Any]) -> dict[str, Any]:
                updated["deferred"] = {"route": route.name, "reason": busy}
                return updated

            await _record(
                store,
                session,
                goal,
                defer,
                {
                    "action": "deferred",
                    "route": route.name,
                    "from": describe(signature),
                    "reason": f"{reason}; {busy}"[:500],
                    "actor": "core",
                },
            )
        return {"outcome": "deferred", "route": route.name, "reason": busy}
    saved = await _switch(
        store,
        session,
        goal,
        route,
        current,
        reason=reason,
        actor="core",
        action="routed",
        accept_compaction=policy.adopt,
    )
    return {
        "outcome": "routed",
        "route": route.name,
        "status": (saved.metadata.get(ROUTING_KEY) or {}).get("status"),
    }


async def _adopt(
    store: NebulaStore,
    session: ChatSession,
    goal: ChatGoal,
    route: Route,
    signature: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    """A goal already on its route (by hand or queued) is in policy: no switch."""

    def adopt(state: dict[str, Any]) -> dict[str, Any]:
        state.update(
            owned=True,
            applied=signature,
            route=route.name,
            status="in_policy",
            released=False,
            main_models=_with_main_model(state, signature.get("model")),
        )
        return state

    await _record(
        store,
        session,
        goal,
        adopt,
        {
            "action": "in_policy",
            "route": route.name,
            "to": describe(signature),
            "reason": f"{reason}: the current or pending runtime already matches",
            "actor": "core",
        },
    )
    return {"outcome": "in_policy", "route": route.name}


async def _note_status(
    store: NebulaStore,
    session: ChatSession,
    goal: ChatGoal,
    state: Mapping[str, Any],
    status: str,
    route: Route | None,
    signature: Mapping[str, Any],
    reason: str,
) -> dict[str, Any]:
    """Record a non-switching status once per route and runtime."""

    key = {
        "status": status,
        "route": route.name if route else None,
        "runtime": signature,
    }
    if state.get("noted") != key:

        def note(updated: dict[str, Any]) -> dict[str, Any]:
            updated.update(status=status, noted=key)
            return updated

        await _record(
            store,
            session,
            goal,
            note,
            {
                "action": status,
                "route": route.name if route else None,
                "from": describe(signature),
                "reason": reason[:500],
                "actor": "core",
            },
        )
    return {"outcome": status, "route": route.name if route else None, "reason": reason}


# --------------------------------------------------------------------------
# Explicit operator and Butler route
# --------------------------------------------------------------------------


async def route_goal_runtime(
    store: NebulaStore,
    session_id: str,
    *,
    route: str,
    reason: str,
    actor: str,
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Explicitly route one goal: a route name, ``auto`` or ``release``.

    A named route pins the goal to it; ``auto`` hands the goal to the policy
    (and switches now if its stage selects a different route); ``release``
    leaves the current runtime and stops routing the goal. A busy goal gets
    the waiting-for-idle pending switch that applies at its next idle boundary.
    """

    try:
        policy = await active_policy(store, environ)
    except RoutingConfigError as exc:
        raise RoutingRefused(str(exc)) from exc
    # Pinning (release) and unpinning (auto) need no routing policy: a pin
    # only keeps the goal's runtime. A named route needs one.
    if policy is None and route not in {"auto", "release"}:
        raise RoutingRefused(
            "goal runtime routing is off; save Settings → Automation → Goal "
            "models and wait for Butler's next check-in, or set "
            f"{ENABLED_ENV}=1 and {CONFIG_ENV} in Core's service environment"
        )
    reason = " ".join(str(reason or "").split())[:500]
    if not reason:
        raise RoutingRefused("give a reason for routing this goal")
    session = await store.get(ChatSession, session_id)
    if not _routable(session):
        raise RoutingRefused("only a saved main goal chat can be routed")
    goal = await _goal_for(store, session)
    if goal is None or goal.status in {
        ChatGoalStatus.COMPLETED,
        ChatGoalStatus.CANCELLED,
    }:
        raise RoutingRefused("this chat has no open goal")
    project = await store.get(Engagement, session.engagement_id)
    if policy is not None and not policy.in_scope(project, session.id, goal.id):
        raise RoutingRefused(
            f"this goal is outside the routing policy's projects/goals scope ({CONFIG_ENV})"
        )
    if (
        route not in {"auto", "release"}
        and policy is not None
        and policy.route(route) is None
    ):
        raise RoutingRefused(
            "choose auto, release or one of the routes: "
            + ", ".join(item.name for item in policy.routes)
        )
    state = dict(session.metadata.get(ROUTING_KEY) or {})
    if route not in {"auto", "release"} and runtime_pinned(state):
        # Pinned: unpin (auto) first; release just re-pins where it is.
        raise RoutingRefused(PIN_REFUSAL)
    current, pending = await effective_config(store, session)
    signature = config_signature(current)
    if pending == "needs_review":
        raise RoutingRefused(
            "this goal's pending runtime switch needs review; resolve it first"
        )
    if route == "release":
        if dry_run:
            return {"dry_run": True, "outcome": "release", "runtime": signature}

        # The operator pins in Goal models; Butler pins when the operator asks.
        kind = "operator" if actor == "operator" else "butler"
        # A pin keeps the deep subagent tier the goal has now, beside the
        # main and bulk runtime its Assistant settings already hold.
        deep = (
            await deep_subagent_runtime(store, session)
            if not runtime_pinned(state)
            else (state.get(PINNED_DEEP_KEY), "")
        )[0]

        def release(updated: dict[str, Any]) -> dict[str, Any]:
            updated.update(
                owned=False,
                released=True,
                release_kind=kind,
                released_by=kind,
                override=None,
                applied=None,
                status="released",
            )
            updated[PINNED_DEEP_KEY] = deep
            return updated

        await _record(
            store,
            session,
            goal,
            release,
            {
                "action": "released",
                "from": describe(signature),
                "reason": reason,
                "actor": actor,
            },
        )
        return {"outcome": "released", "runtime": signature}
    if policy is None:
        # Routing is off: unpinning only clears the pin.
        if dry_run:
            return {"dry_run": True, "outcome": "unpinned", "runtime": signature}

        def unpin(updated: dict[str, Any]) -> dict[str, Any]:
            updated.update(
                released=False,
                release_kind=None,
                released_by=None,
                override=None,
                status="unpinned",
            )
            return updated

        await _record(
            store,
            session,
            goal,
            unpin,
            {"action": "unpinned", "reason": reason, "actor": actor},
        )
        return {"outcome": "unpinned", "runtime": signature}
    planned = {
        **state,
        "override": None if route == "auto" else route,
        "owned": True,
        "released": False,
    }
    target_route, why = await desired_route(
        store, policy, session, goal, planned, utc_now()
    )
    stage_route = target_route
    switcher = store.runtime_switch_service
    busy = await switcher.reason(session) if switcher is not None else None
    if target_route is not None and planned["override"] is None:
        target_route = policy.matching(target_route, signature, current) or target_route
    in_policy = target_route is None or matches_route(
        signature, target_route, current, strict=policy.strict
    )
    if in_policy and stage_route is not None and planned["override"] is None:
        other = await _leave_spent_account(
            store, policy, stage_route, target_route, planned, utc_now()
        )
        if other is not None:
            why = f"{why}; {target_route.name} is out of usage"
            target_route, in_policy = other, False
    if target_route is not None and not in_policy:
        if planned["override"] is None:
            target_route = await _choose_route(
                store, policy, target_route, signature, current, planned, utc_now()
            )
        # Only a switch needs the route's runtime. A goal already on one of
        # its stage's models is unpinned there although another is unavailable.
        await check_route_ready(store, target_route, state=state)
    plan = {
        "route": target_route.name if target_route else None,
        "why": why or "no route matches the goal's stage",
        "from": signature,
        "to": (
            target_signature(target_route, signature)
            if target_route is not None
            else signature
        ),
        "would_switch": not in_policy,
        "busy": busy,
    }
    if dry_run:
        return {"dry_run": True, **plan}

    def own(updated: dict[str, Any]) -> dict[str, Any]:
        updated.update(
            override=planned["override"],
            owned=True,
            released=False,
            release_kind=None,
            applied=signature,
            route=target_route.name if target_route else None,
            status="in_policy",
            noted=None,
            main_models=_with_main_model(updated, signature.get("model")),
        )
        return updated

    if in_policy:
        await _record(
            store,
            session,
            goal,
            own,
            {
                "action": "in_policy",
                "route": plan["route"],
                "to": describe(signature),
                "reason": f"{reason} ({plan['why']})",
                "actor": actor,
            },
        )
        return {"outcome": "in_policy", **plan}
    assert target_route is not None
    saved = await _switch(
        store,
        session,
        goal,
        target_route,
        current,
        reason=f"{reason} ({plan['why']})",
        actor=actor,
        action="routed",
        extra_state={"override": planned["override"], "released": False, "release_kind": None, "noted": None},
        accept_compaction=policy.adopt,
    )
    return {
        "outcome": (saved.metadata.get(ROUTING_KEY) or {}).get("status", "routed"),
        **plan,
    }


async def routing_status(
    store: NebulaStore,
    session_id: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only routing view of one goal chat."""

    try:
        policy = await active_policy(store, environ)
        problem = None
    except RoutingConfigError as exc:  # diagnostic-expected: returned as config_error
        policy, problem = None, str(exc)
    session = await store.get(ChatSession, session_id)
    current, pending = await effective_config(store, session)
    result: dict[str, Any] = {
        "enabled": policy is not None,
        "config_error": problem,
        "runtime": config_signature(current),
        "pending_switch": pending,
        "state": session.metadata.get(ROUTING_KEY) or {},
    }
    goal = await _goal_for(store, session)
    if policy is not None and goal is not None:
        state = session.metadata.get(ROUTING_KEY) or {}
        route, why = await desired_route(store, policy, session, goal, state, utc_now())
        result["desired_route"] = route.name if route else None
        result["why"] = why
    return result


# --------------------------------------------------------------------------
# Rate-limit fallback
# --------------------------------------------------------------------------


def is_rate_limit_failure(turn: HarnessTurn) -> bool:
    """Whether a harness turn stopped at a usage or rate limit."""

    diagnostic = turn.metadata.get("diagnostic")
    diagnostic = diagnostic if isinstance(diagnostic, dict) else {}
    if diagnostic.get("reason_code") == "model_refusal":
        # A refusal is the model's decision, not a limit: it waits for the
        # operator and never moves to the fallback runtime (model_refusal).
        return False
    if diagnostic.get("reason_code") in _RATE_LIMIT_REASONS:
        return True
    info = diagnostic.get("vendor_error_info")
    if isinstance(info, dict):
        if info.get("api_error_status") == 429:
            return True
        if {"rateLimitExceeded", "usageLimitExceeded"} & set(info):
            return True
    elif info in {"rateLimitExceeded", "usageLimitExceeded", "rate_limit"}:
        return True
    return bool(_RATE_LIMIT_TEXT.search(str(turn.error or "")))


async def run_goal_turn_on_fallback(
    runtime: Any,
    harness_turn_id: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Rerun a rate-limited harness goal turn on another account or runtime.

    The same model on another account the stage lists comes first, then the
    route's ``fallback``.

    Returns whether the goal continues on the fallback (the caller then skips
    its own failure handling). Any refusal leaves the failure as it was.
    """

    from .chat_goals import ChatGoalService, GoalWrite

    store: NebulaStore = runtime.store
    try:
        policy = await active_policy(store, environ)
    except RoutingConfigError:  # diagnostic-expected: recorded at the next boundary
        return False
    if policy is None:
        return False
    turn = await store.get(HarnessTurn, harness_turn_id)
    if (
        turn.origin != HarnessTurnOrigin.CHAT
        or turn.status not in {HarnessTurnStatus.FAILED, HarnessTurnStatus.INTERRUPTED}
        or not turn.chat_turn_id
        or not turn.chat_session_id
        or not is_rate_limit_failure(turn)
    ):
        return False
    owner = await store.get(ChatTurn, turn.chat_turn_id)
    if not owner.goal_id:
        return False
    session = await store.get(ChatSession, turn.chat_session_id)
    state = dict(session.metadata.get(ROUTING_KEY) or {})
    route = policy.route(state.get("route"))
    fallback = policy.route(route.fallback) if route is not None else None
    if (
        route is None
        or state.get("owned") is not True
        or route.main.backend != "harness"
        or session.backend != ChatBackend.HARNESS
        or session.harness_profile_id != route.main.harness_profile_id
    ):
        return False
    goals = ChatGoalService(store)
    goal = await goals.get(session.id)
    if goal.id != owner.goal_id or not (
        goal.status == ChatGoalStatus.RUNNING
        or (goal.status == ChatGoalStatus.PAUSED and goal.blocked_reason == turn.error)
    ):
        return False
    switcher = store.runtime_switch_service
    if switcher is not None and await switcher.reason(session):
        # A switch must not wait behind this turn's own recovery; the normal
        # failure handling keeps the goal.
        return False
    now = utc_now()
    until = now + timedelta(seconds=route.fallback_cooldown_seconds)
    limited = {
        **_limited_profiles(state, now),
        str(route.main.profile_id): until.isoformat(),
    }
    accounts: list[Route] = []
    if policy.route(state.get("override")) is None:
        # A named route stays on the account the operator or Butler chose.
        group = next((r for r in policy.routes if route.name in r.alternatives), route)
        accounts = _other_accounts(policy, group, route)
    target = await _first_ready(store, accounts, {LIMITED_KEY: limited}, now)
    same_model = target is not None
    if target is None:
        if fallback is None or (
            fallback.main.backend == "harness" and fallback.main.profile_id in limited
        ):
            return False
        try:
            await check_route_ready(store, fallback, now=now)
        except RoutingRefused as exc:
            record_caught_exception(
                "chat",
                "chat.goal.runtime_fallback_refused",
                "A rate-limited goal turn could not use its fallback runtime.",
                exc,
                stage="goal-runtime-routing",
            )
            return False
        target = fallback
    current, _ = await effective_config(store, session)
    try:
        await _switch(
            store,
            session,
            goal,
            target,
            current,
            reason=(
                f"the {route.name} harness turn stopped at a usage or rate limit; "
                + (
                    f"the goal continues on {target.name}, the same model on "
                    "another account"
                    if same_model
                    else f"this turn runs on {target.name}, and {route.name} is "
                    f"tried again after {until.isoformat()}"
                )
            ),
            actor="core",
            action="rate_limit_fallback",
            extra_state={
                LIMITED_KEY: limited,
                "cooldown": None
                if same_model
                else {
                    "route": route.name,
                    "until": until.isoformat(),
                    "turn_id": turn.id,
                },
            },
            accept_compaction=policy.adopt,
        )
    except Exception:  # diagnostic-expected: _switch recorded the cause
        return False
    goal = await goals.get(session.id)
    if goal.status == ChatGoalStatus.PAUSED:
        try:
            await goals.write(
                session.id, GoalWrite(expected_revision=goal.revision, action="resume")
            )
        except (ConflictError, NotFoundError, ValueError):
            # diagnostic-expected: an operator action on the goal wins; it
            # stays on the fallback runtime and resumes from there.
            return False
    dispatched = await runtime.dispatch_running_goal(
        session.id, ACCOUNT_INSTRUCTION if same_model else FALLBACK_INSTRUCTION
    )
    return (
        dispatched is not None
        or (await goals.get(session.id)).status == ChatGoalStatus.RUNNING
    )


# --------------------------------------------------------------------------
# Reviewer independence
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Butler supervisor tool
# --------------------------------------------------------------------------

_TOOL_INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "session_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "route": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": (
                "A route name from the policy; release pins the goal to its "
                "current runtime (use when the operator asks to pin it); auto "
                "unpins it so routing and quota moves apply again."
            ),
        },
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
        "dry_run": {"type": "boolean", "default": False},
    },
    "required": ["session_id", "route", "reason"],
    "additionalProperties": False,
}


class ButlerGoalRuntimeRouting:
    """Butler's explicit goal runtime route, behind the supervisor kill switch."""

    def __init__(
        self,
        store: NebulaStore,
        project_id: str,
        *,
        actor: str = "butler",
        policy_loader: Callable[[], Any] | None = None,
    ) -> None:
        self.store = store
        self.project_id = project_id
        self.actor = actor
        self._policy_loader = policy_loader

    async def route(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from .butler_supervisor_policy import load_policy, write_audit

        policy = (self._policy_loader or load_policy)()
        policy.require_enabled()
        session_id = str(arguments["session_id"])
        session = await self.store.get(ChatSession, session_id)
        if session.engagement_id not in {self.project_id, *policy.hygiene_project_ids}:
            raise PermissionError(
                "choose a goal chat in this project or a supervised hygiene project"
            )
        audit = {
            "tool": "route_goal_runtime",
            "project_id": session.engagement_id,
            "session_id": session_id,
            "route": arguments.get("route"),
            "dry_run": bool(arguments.get("dry_run")),
            "actor": self.actor,
        }
        try:
            result = await route_goal_runtime(
                self.store,
                session_id,
                route=str(arguments["route"]),
                reason=str(arguments.get("reason") or ""),
                actor=f"butler:{self.actor}",
                dry_run=bool(arguments.get("dry_run")),
            )
        except RoutingRefused as exc:
            write_audit(policy, {**audit, "allowed": False, "detail": str(exc)})
            raise
        write_audit(
            policy, {**audit, "allowed": True, "outcome": result.get("outcome")}
        )
        return result

    def actions(self) -> list[AnalysisTool]:
        return [
            AnalysisTool(
                ToolSpec(
                    name=TOOL_NAME,
                    description=(
                        "Route one goal chat's runtime under the operator's goal "
                        "runtime routing policy (NEBULA_GOAL_RUNTIME_ROUTING): a "
                        "route name pins the goal to that route, auto hands it to "
                        "the stage policy, release stops routing it. The switch is "
                        "an audited Assistant settings change that keeps the goal's "
                        "MCP servers; a busy goal switches at its next idle turn "
                        "boundary. Refused while routing is off, outside its scope, "
                        "or toward a harness profile without a verified Test turn. "
                        "dry_run shows the plan without changing anything."
                    ),
                    input_schema=_TOOL_INPUT,
                    output_schema={"type": "object", "additionalProperties": True},
                    risk_class=RiskClass.WORKSPACE_WRITE,
                    idempotency=IdempotencyBehavior.NON_IDEMPOTENT,
                ),
                self.route,
            )
        ]
