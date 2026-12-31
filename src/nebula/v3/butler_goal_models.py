"""The operator's Goal models setting: a runtime per Work stage for goals.

The operator assigns a runtime (provider or harness, model, effort) to each
Work stage label, plus a default ("Any stage") for goals whose stage has no
row of its own, goals with no stage, and goals Butler starts. Stage labels are
the projects' own Work stage data; Nebula ships none.

* Saving (``PUT /butler/goal-models``) changes nothing at once. Butler's next
  scheduled Nebula-wide check-in copies the saved rows to ``applied``
  (``apply_saved_goal_models``).
* Goal runtime routing (``goal_runtime_routing.py``) follows ``applied`` as an
  adopting, strict policy (``applied_policy``): at each goal's next turn
  boundary Core moves an unpinned goal whose runtime differs to its stage's
  runtime, through the same Assistant settings switch the chat itself uses,
  so a running turn finishes first. A goal whose runtime someone changes by
  hand is pinned; ``POST /chat/sessions/{id}/goal/runtime-route`` with
  ``release`` pins a goal and ``auto`` unpins it. The operator pins with Pin
  in the section, Butler with its route tool when asked; a pinned goal keeps
  its runtime and efforts against Butler's settings changes, routing and
  harness failover (``goal_runtime_routing.runtime_pinned``).
* ``{{nebula.goal_models}}`` in BUTLER.md is replaced with the applied rows
  whenever Core gives BUTLER.md to Butler (``expand_goal_models``).

The service environment's routing policy (``NEBULA_GOAL_RUNTIME_ROUTING``),
when its master switch is on, still wins over this setting.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .database import EntityRow
from .domain import (
    BULK_CHECK_IN_DEFAULT,
    ButlerGoalModels,
    ButlerGlobalState,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    Engagement,
    EngagementStatus,
    GoalModelChoice,
    GoalModelRow,
    GoalModelRuntime,
    HarnessProfile,
    ProviderProfile,
    utc_now,
)
from .providers import SUBAGENT_EFFORTS
from .storage import NebulaStore, NotFoundError
from .stored_entities import decode_stored

GOAL_MODELS_ID = "butler-goal-models"
TEMPLATE = "{{nebula.goal_models}}"
_TEMPLATE_PATTERN = re.compile(r"\{\{\s*nebula\.goal_models\s*\}\}")
DEFAULT_ROUTE = "default"
_PROVIDER_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh"}
_LIVE = (
    ChatGoalStatus.DRAFT,
    ChatGoalStatus.RUNNING,
    ChatGoalStatus.PAUSED,
    ChatGoalStatus.BLOCKED,
)
GOAL_LIST_LIMIT = 500
CYBER_LABELS = {
    "standard": "standard cyber access",
    "daybreakBlue": "Daybreak Blue",
    "daybreakRed": "Daybreak Red",
}


SUBAGENT_TIER_GUIDANCE = (
    "Subagent tiers: a goal's main agent starts each subagent on the bulk or "
    "the deep tier (start_subagent tier), never on a model it names. Bulk is "
    "for sweeps, command runs, log and index pulls and mechanical edits. Deep "
    "is for proofs, root-causing, exploit reasoning, deciding between "
    "hypotheses, reviews and any task that says prove or resolve every "
    "branch. When you delegate or instruct a goal, send proof, validation "
    "and resolve-every-branch work to the deep tier. A stage with no deep "
    "tier runs deep work on bulk: tell the operator instead of pinning a "
    "reasoning-heavy goal to a bulk-only model. A bulk check-in (Core's "
    "quiet_subagent event: a bulk subagent made many tool calls without a "
    "report or message) is a signal, not a stop: have the goal ask that "
    "subagent with message_subagent to report what it has, then start the "
    "remaining work on the deep tier."
)


STAGE_HANDOFF_GUIDANCE = (
    "A stage that opens as a goal of its own: when a goal's Work item is ready "
    "for that stage, do not move the item there or let the goal continue it. "
    "Call nebula.supervisor.hand_off_stage with the item and its evidence. "
    "Core has a fresh reviewer check the stage's entry condition, then opens "
    "one goal for the item on the stage's models and moves the item to it; the "
    "first goal keeps its other work. If the first goal's model refuses the "
    "work before the condition is shown, pass unproven_reason: the new goal "
    "opens without the check and must show the condition first."
)


class GoalModelsUpdate(BaseModel):
    default: GoalModelRow | None = None
    stages: list[GoalModelRow] = Field(default_factory=list, max_length=64)
    # Omitted keeps the saved bulk check-in; 0 turns it off.
    bulk_check_in_tool_calls: int | None = Field(default=None, ge=0, le=100_000)
    expected_revision: int = Field(ge=0)


class GoalModelsError(ValueError):
    """The saved rows name a runtime Core cannot use."""


# --------------------------------------------------------------------------
# Reading and applying
# --------------------------------------------------------------------------


async def read_goal_models(store: NebulaStore) -> ButlerGoalModels | None:
    return await store.find_entity(ButlerGoalModels, "id", GOAL_MODELS_ID)


def saved_rows(models: ButlerGoalModels | None) -> dict[str, Any]:
    """The saved rows as the snapshot ``applied`` holds."""

    if models is None:
        return {"default": None, "stages": []}
    return {
        "default": models.default.model_dump(mode="json") if models.default else None,
        "stages": [row.model_dump(mode="json") for row in models.stages],
    }


def _rows(snapshot: dict[str, Any] | None) -> tuple[GoalModelRow | None, list[GoalModelRow]]:
    if not snapshot:
        return None, []
    default = snapshot.get("default")
    return (
        GoalModelRow.model_validate(default) if default else None,
        [GoalModelRow.model_validate(row) for row in snapshot.get("stages") or []],
    )


async def apply_saved_goal_models(store: NebulaStore) -> dict[str, Any] | None:
    """Make the saved rows the ones routing follows; Butler's check-in calls it.

    Returns what changed, or ``None`` when the applied rows already match.
    """

    models = await read_goal_models(store)
    if models is None:
        return None
    snapshot = saved_rows(models)
    if models.applied == snapshot:
        return None
    now = utc_now()
    await store.update(
        ButlerGoalModels,
        models.id,
        {"applied": snapshot, "applied_revision": models.revision, "applied_at": now},
        expected_revision=models.revision,
    )
    return {"applied_revision": models.revision, "applied_at": now.isoformat()}


# --------------------------------------------------------------------------
# Routing policy
# --------------------------------------------------------------------------

_POLICY_CACHE: dict[str, Any] = {}


def _slug(label: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", label).strip("-").lower()[:40] or "stage"
    name, index = f"stage-{base}", 2
    while name in taken:
        name, index = f"stage-{base}-{index}", index + 1
    taken.add(name)
    return name


def _route_main(runtime: GoalModelRuntime) -> dict[str, Any]:
    harness = runtime.backend == "harness"
    effort = runtime.effort
    if not harness and effort not in _PROVIDER_EFFORTS:
        effort = None
    return {
        "backend": runtime.backend,
        "provider_id": None if harness else runtime.profile_id,
        "harness_profile_id": runtime.profile_id if harness else None,
        "model": runtime.model,
        "reasoning_effort": effort,
        "cyber_access_program": runtime.cyber_access_program if harness else None,
    }


def _route_subagents(
    runtime: GoalModelRuntime, *, chosen: bool = True
) -> dict[str, Any]:
    """``chosen`` is false when subagents only follow the main runtime.

    A harness main agent's effort is then not forced on its subagents.
    """

    harness = runtime.backend == "harness"
    allowed = SUBAGENT_EFFORTS if harness else _PROVIDER_EFFORTS
    effort = runtime.effort if runtime.effort in allowed else None
    if harness and not chosen:
        effort = None
    return {
        "provider_id": None if harness else runtime.profile_id,
        "harness_profile_id": runtime.profile_id if harness else None,
        "model": runtime.model,
        "reasoning_effort": effort,
        # The setting picks where subagents run, never whether a goal has them.
        "only_if_allowed": True,
    }


def chosen_subagents(
    row: GoalModelRow, runtime: GoalModelChoice
) -> GoalModelRuntime | None:
    """The bulk runtime chosen for goals on ``runtime``: its own, else the row's."""

    return runtime.subagents or row.subagents


def subagents_on(row: GoalModelRow, runtime: GoalModelChoice) -> GoalModelRuntime:
    """The bulk runtime of a goal of ``row`` that runs on ``runtime``.

    A row that lists several models may list one model once per account. Bulk
    subagents on that same model then follow the goal's account, so they do
    not stay behind on an account that has run out.
    """

    if runtime.subagents is not None:
        return runtime.subagents
    bulk = row.subagents
    if bulk is None:
        return runtime
    if (
        row.alternatives
        and bulk.backend == runtime.backend == "harness"
        and bulk.model == runtime.model
    ):
        return bulk.model_copy(update={"profile_id": runtime.profile_id})
    return bulk


def bulk_for(row: GoalModelRow, runtime: GoalModelChoice) -> dict[str, Any]:
    return _route_subagents(
        subagents_on(row, runtime), chosen=chosen_subagents(row, runtime) is not None
    )


def policy_from_rows(
    default: GoalModelRow | None, stages: list[GoalModelRow]
) -> Any:
    """The adopting, strict routing policy these rows describe, or ``None``."""

    from .goal_runtime_routing import RoutingPolicy

    routes: list[dict[str, Any]] = []
    taken = {DEFAULT_ROUTE}

    def add(name: str, labels: list[str], row: GoalModelRow, main: GoalModelChoice) -> None:
        fallback = f"{name}.fallback" if row.fallback is not None else None
        deep = (
            _route_subagents(row.deep_subagents)
            if row.deep_subagents is not None
            else None
        )
        if fallback is not None:
            routes.append(
                {
                    "name": fallback,
                    "stages": [],
                    "main": _route_main(row.fallback),
                    "subagents": _route_subagents(row.fallback, chosen=False),
                    "deep_subagents": deep,
                }
            )

        def one(route_name: str, stages: list[str], runtime: GoalModelChoice) -> dict[str, Any]:
            route: dict[str, Any] = {
                "name": route_name,
                "stages": stages,
                "main": _route_main(runtime),
                "subagents": bulk_for(row, runtime),
                # A model's own subagents run both tiers.
                "deep_subagents": _route_subagents(runtime.subagents)
                if runtime.subagents is not None
                else deep,
            }
            if fallback is not None and runtime.backend == "harness":
                route["fallback"] = fallback
            return route

        others = [
            one(f"{name}.{index}", [], runtime)
            for index, runtime in enumerate(row.alternatives, start=2)
        ]
        first = one(name, labels, main)
        first["alternatives"] = [item["name"] for item in others]
        routes.extend([first, *others])

    if default is not None and default.main is not None:
        add(DEFAULT_ROUTE, [], default, default.main)
    for row in stages:
        if row.main is not None and row.stage.strip():
            add(_slug(row.stage, taken), [row.stage], row, row.main)
    if not routes:
        return None
    return RoutingPolicy.model_validate(
        {
            "routes": routes,
            "projects": ["*"],
            "default_route": DEFAULT_ROUTE
            if default is not None and default.main is not None
            else None,
            "adopt": True,
            "strict": True,
        }
    )


async def applied_stage_row(store: NebulaStore, label: str) -> GoalModelRow | None:
    """The applied Goal models row for a Work stage label."""

    models = await read_goal_models(store)
    if models is None:
        return None
    wanted = " ".join(label.split()).casefold()
    return next(
        (
            row
            for row in _rows(models.applied)[1]
            if " ".join(row.stage.split()).casefold() == wanted
        ),
        None,
    )


async def applied_policy(store: NebulaStore) -> Any:
    """The routing policy Butler's latest check-in applied, or ``None``."""

    try:
        models = await read_goal_models(store)
    except NotFoundError:  # diagnostic-expected: an unknown kind on an old Core
        return None
    if models is None or not models.applied:
        return None
    key = f"{models.id}:{models.applied_revision}:{models.applied_at}"
    if key in _POLICY_CACHE:
        return _POLICY_CACHE[key]
    policy = policy_from_rows(*_rows(models.applied))
    _POLICY_CACHE.clear()
    _POLICY_CACHE[key] = policy
    return policy


def bulk_check_in_threshold(models: ButlerGoalModels | None) -> int:
    """Tool calls without a report before Core signals a bulk subagent; 0 is off."""

    return models.bulk_check_in_tool_calls if models is not None else BULK_CHECK_IN_DEFAULT


async def default_goal_runtime(store: NebulaStore) -> GoalModelRuntime | None:
    """The runtime a goal Butler starts without naming one runs on."""

    models = await read_goal_models(store)
    if models is None or not models.applied:
        return None
    default, _ = _rows(models.applied)
    return default.main if default is not None else None


# --------------------------------------------------------------------------
# Validation and labels
# --------------------------------------------------------------------------


async def _validate_runtime(
    store: NebulaStore, runtime: GoalModelRuntime, where: str
) -> None:
    try:
        if runtime.backend == "harness":
            profile = await store.get(HarnessProfile, runtime.profile_id)
            caps = profile.capabilities
            if caps.models and runtime.model not in caps.models:
                raise GoalModelsError(f"{where}: {profile.name} does not offer {runtime.model}")
            option = next(
                (item for item in caps.model_options if item.model == runtime.model),
                None,
            )
            efforts = {item.id for item in option.reasoning_efforts} if option else set()
            if runtime.effort and efforts and runtime.effort not in efforts:
                raise GoalModelsError(
                    f"{where}: {profile.name} offers {', '.join(sorted(efforts))} "
                    f"effort for {runtime.model}, not {runtime.effort}"
                )
            programs = set(option.cyber_access_programs or []) if option else set()
            if runtime.cyber_access_program and runtime.cyber_access_program not in programs:
                raise GoalModelsError(
                    f"{where}: {profile.name} does not offer "
                    f"{CYBER_LABELS[runtime.cyber_access_program]} for {runtime.model}"
                )
        else:
            if runtime.cyber_access_program is not None:
                raise GoalModelsError(f"{where}: cyber access applies to a harness only")
            provider = await store.get(ProviderProfile, runtime.profile_id)
            if provider.model_allowlist and runtime.model not in provider.model_allowlist:
                raise GoalModelsError(f"{where}: {provider.name} does not allow {runtime.model}")
            if runtime.effort and runtime.effort not in _PROVIDER_EFFORTS:
                raise GoalModelsError(f"{where}: choose a provider effort Nebula supports")
    except NotFoundError as exc:
        raise GoalModelsError(
            f"{where}: the {runtime.backend} profile {runtime.profile_id} no longer exists"
        ) from exc


async def validate_rows(
    store: NebulaStore, default: GoalModelRow | None, stages: list[GoalModelRow]
) -> None:
    seen: set[str] = set()
    for row in stages:
        label = " ".join(row.stage.split())
        if not label:
            raise GoalModelsError("every stage row needs a stage label")
        if label.casefold() in seen:
            raise GoalModelsError(f"stage {label!r} is listed twice")
        seen.add(label.casefold())
    for name, row in [("Any stage", default), *[(r.stage, r) for r in stages]]:
        if row is None:
            continue
        for part in ("main", "subagents", "deep_subagents", "fallback"):
            runtime = getattr(row, part)
            if runtime is not None:
                await _validate_runtime(store, runtime, f"{name} {part}")
                if part in {"subagents", "deep_subagents"}:
                    _check_subagent_effort(runtime, f"{name} {part}")
        for index, choice in enumerate([row.main, *row.alternatives], start=1):
            if choice is not None and choice.subagents is not None:
                where = f"{name} model {index} subagents"
                await _validate_runtime(store, choice.subagents, where)
                _check_subagent_effort(choice.subagents, where)
        if row.handoff is not None and (name == "Any stage" or row.main is None):
            raise GoalModelsError(
                f"{name}: a goal of its own needs a stage row with a main runtime"
            )
        if row.alternatives and row.main is None:
            raise GoalModelsError(f"{name}: choose a first model before adding more")
        listed = {_runtime_key(row.main)} if row.main is not None else set()
        for index, runtime in enumerate(row.alternatives, start=2):
            await _validate_runtime(store, runtime, f"{name} model {index}")
            if _runtime_key(runtime) in listed:
                raise GoalModelsError(f"{name}: {runtime.model} is listed twice")
            listed.add(_runtime_key(runtime))
        if (
            row.main is None
            and (row.subagents or row.deep_subagents or row.fallback)
            and name != "Any stage"
        ):
            raise GoalModelsError(f"{name}: choose a main runtime before its subagents or fallback")
    if default is not None and default.main is None and (
        default.subagents or default.deep_subagents or default.fallback
    ):
        raise GoalModelsError("Any stage: choose a main runtime first")
    try:
        policy_from_rows(default, stages)
    except ValueError as exc:
        # Never save rows routing cannot load: they would stop all routing.
        raise GoalModelsError(f"Goal routing cannot use these rows: {exc}") from exc


def _check_subagent_effort(runtime: GoalModelRuntime, where: str) -> None:
    if runtime.effort and runtime.effort not in SUBAGENT_EFFORTS:
        raise GoalModelsError(
            f"{where}: subagents cannot run at {runtime.effort!r} effort; "
            "choose one of " + ", ".join(SUBAGENT_EFFORTS)
        )


def _runtime_key(runtime: GoalModelRuntime) -> tuple[str, str, str]:
    return (runtime.backend, runtime.profile_id, runtime.model)


async def _profile_names(store: NebulaStore) -> dict[tuple[str, str], str]:
    names: dict[tuple[str, str], str] = {}
    async for profile in store.iter_readable_entities(HarnessProfile):
        names[("harness", profile.id)] = profile.name
    async for provider in store.iter_readable_entities(ProviderProfile):
        names[("provider", provider.id)] = provider.name
    return names


def describe_runtime(runtime: GoalModelRuntime, names: dict[tuple[str, str], str]) -> str:
    profile = names.get((runtime.backend, runtime.profile_id), runtime.profile_id)
    text = f"{profile} / {runtime.model}"
    extras = [f"{runtime.effort} effort"] if runtime.effort else []
    if runtime.cyber_access_program:
        extras.append(CYBER_LABELS[runtime.cyber_access_program])
    return text + (", " + ", ".join(extras) if extras else "")


def render_rows(
    default: GoalModelRow | None,
    stages: list[GoalModelRow],
    names: dict[tuple[str, str], str],
) -> str:
    def line(label: str, row: GoalModelRow | None) -> str:
        if row is None or row.main is None:
            return f"- {label}: as Any stage"

        def listed(choice: GoalModelChoice) -> str:
            own = choice.subagents
            return describe_runtime(choice, names) + (
                f" (its subagents {describe_runtime(own, names)})" if own else ""
            )

        text = f"- {label}: {listed(row.main)}"
        text += "".join(f", or {listed(other)}" for other in row.alternatives)
        bulk = (
            describe_runtime(row.subagents, names)
            if row.subagents is not None
            else "as main"
        )
        text += f"; bulk subagents {bulk}"
        text += (
            f"; deep subagents {describe_runtime(row.deep_subagents, names)}"
            if row.deep_subagents is not None
            else "; deep subagents as bulk (no deep tier)"
        )
        if row.fallback is not None and row.main.backend == "harness":
            text += f"; when rate-limited {describe_runtime(row.fallback, names)}"
        if row.handoff is not None:
            text += (
                "; opens as a goal of its own once a reviewer confirms: "
                + " ".join(row.handoff.entry_check.split())
            )
        return text

    lines = ["## Goal models (from Nebula settings)"]
    if default is None or default.main is None:
        lines.append("- Any stage: not set; goals keep the runtime they start on")
    else:
        lines.append(line("Any stage (default, and new goals)", default))
    lines += [line(row.stage, row) for row in stages]
    lines.append(
        "Where a stage lists several models (first is preferred), a goal on any "
        "of them stays there: move goals between them as quota and credits "
        "require. Core moves an unpinned goal on none of them to the first one "
        "that can run at its next turn, and moves a goal whose account is out "
        "of usage to the same model on another listed account. A goal moved to a model its stage does not list is "
        "pinned there until it is moved back to a listed model. A goal pinned "
        "to its runtime (the operator's Pin in Goal models, or "
        "route_goal_runtime release) keeps its model, effort and subagent "
        "runtime: leave it out of quota and credit moves. Pin, unpin (route "
        "auto) or change a pinned goal only when the operator asks."
    )
    if any(row.handoff is not None for row in stages):
        lines.append(STAGE_HANDOFF_GUIDANCE)
    lines.append(SUBAGENT_TIER_GUIDANCE)
    return "\n".join(lines)


async def render_goal_models_block(store: NebulaStore) -> str:
    from .butler_reviewer_models import read_reviewer_models, render_reviewer_lines

    models = await read_goal_models(store)
    names = await _profile_names(store)
    reviewers = render_reviewer_lines(await read_reviewer_models(store), names)
    if models is None or not models.applied:
        block = (
            "## Goal models (from Nebula settings)\n"
            "- No goal models are applied yet; goals keep the runtime they start on."
        )
    else:
        block = render_rows(*_rows(models.applied), names)
    return "\n".join([block, *reviewers])


async def expand_goal_models(store: NebulaStore | None, text: str) -> str:
    """BUTLER.md with ``{{nebula.goal_models}}`` filled from the applied rows."""

    if store is None or not _TEMPLATE_PATTERN.search(text):
        return text
    block = await render_goal_models_block(store)
    return _TEMPLATE_PATTERN.sub(lambda _match: block, text)


# --------------------------------------------------------------------------
# Operator view
# --------------------------------------------------------------------------


async def _stage_catalog(store: NebulaStore) -> list[dict[str, Any]]:
    """Every Work stage label the projects define, in pipeline order."""

    async with store.database.session() as database:
        payloads = (
            await database.scalars(
                select(EntityRow.payload).where(
                    EntityRow.kind == Engagement.entity_kind,
                    func.coalesce(EntityRow.payload["status"].as_string(), "")
                    != EngagementStatus.ARCHIVED.value,
                    func.json_array_length(EntityRow.payload["work_stages"]) > 0,
                )
            )
        ).all()
    found: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        project = decode_stored(Engagement, payload)
        for position, stage in enumerate(project.work_stages):
            key = " ".join(stage.label.split()).casefold()
            entry = found.setdefault(
                key, {"label": stage.label, "projects": 0, "goals": 0, "rank": position}
            )
            entry["projects"] += 1
            entry["rank"] = min(entry["rank"], position)
    return sorted(found.values(), key=lambda item: (item["rank"], item["label"].casefold()))


def _session_runtime(payload: dict[str, Any]) -> dict[str, Any]:
    backend = payload.get("backend")
    pending = (payload.get("metadata") or {}).get("pending_runtime_switch")
    binding = pending.get("binding") if isinstance(pending, dict) else None
    current = {
        "backend": backend,
        "profile_id": payload.get("harness_profile_id")
        if backend == "harness"
        else payload.get("provider_profile_id"),
        "model": payload.get("model"),
    }
    queued = None
    if isinstance(binding, dict) and pending.get("status") == "waiting_for_idle":
        queued = {
            "backend": binding.get("backend"),
            "profile_id": binding.get("harness_profile_id")
            if binding.get("backend") == "harness"
            else binding.get("provider_profile_id"),
            "model": binding.get("model"),
        }
    return {"current": current, "queued": queued}


def _target(policy: Any, label: str | None) -> Any:
    if policy is None:
        return None
    route = policy.route_for_stage(label) if label else None
    return route or policy.default()


async def _goal_rows(
    store: NebulaStore,
    saved_policy: Any,
    pending_apply: bool,
    names: dict[tuple[str, str], str],
    catalog: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    from sqlalchemy import and_
    from sqlalchemy.orm import aliased

    from .chat_work_stage import work_stage_labels_in_projects
    from .goal_runtime_routing import ROUTING_KEY, pinned_by, runtime_pinned

    goal = aliased(EntityRow, name="goal_models_goal")
    project = aliased(EntityRow, name="goal_models_project")
    status = goal.payload["status"].as_string()
    metadata = EntityRow.payload["metadata"]
    async with store.database.session() as database:
        rows = (
            await database.execute(
                select(EntityRow.payload, status, project.payload["name"].as_string())
                .select_from(goal)
                .join(
                    EntityRow,
                    and_(
                        EntityRow.id == goal.payload["session_id"].as_string(),
                        EntityRow.kind == ChatSession.entity_kind,
                        EntityRow.engagement_id == goal.engagement_id,
                    ),
                )
                .join(
                    project,
                    and_(
                        project.id == goal.engagement_id,
                        project.kind == Engagement.entity_kind,
                    ),
                )
                .where(
                    goal.kind == ChatGoal.entity_kind,
                    status.in_([item.value for item in _LIVE]),
                    goal.payload["parent_goal_id"].as_string().is_(None),
                    func.coalesce(project.payload["status"].as_string(), "")
                    != EngagementStatus.ARCHIVED.value,
                    func.coalesce(
                        metadata["control_assistant"].as_boolean(), False
                    ).is_(False),
                    metadata["archived_at"].as_string().is_(None),
                    metadata["subagent_id"].as_string().is_(None),
                    metadata["temporary_assistant"].as_boolean().is_not(True),
                    metadata["side_chat"].as_boolean().is_not(True),
                )
                .order_by(EntityRow.updated_at.desc())
                .limit(GOAL_LIST_LIMIT)
            )
        ).all()
        by_chat, _rank = await work_stage_labels_in_projects(
            database, {payload.get("engagement_id") for payload, *_ in rows}
        )
    counts = {"goals": len(rows), "pinned": 0, "off_model": 0}
    stage_goals: dict[str, int] = {}
    on_models: dict[str, dict[str, int]] = {}
    listed: list[dict[str, Any]] = []
    for payload, status, project_name in rows:
        session_id = payload.get("id")
        label = by_chat.get(session_id)
        if label:
            stage_goals[label.casefold()] = stage_goals.get(label.casefold(), 0) + 1
        state = (payload.get("metadata") or {}).get(ROUTING_KEY) or {}
        pinned = bool(state.get("released"))
        locked = runtime_pinned(state)
        by = pinned_by(state)
        counts["pinned"] += pinned
        runtime = _session_runtime(payload)
        route = _target(saved_policy, label)
        if route is None:
            continue
        group = [
            {"backend": item.main.backend, "profile_id": item.main.profile_id, "model": item.main.model}
            for item in saved_policy.group(route)
        ]
        wanted = group[0]
        effective = runtime["queued"] or runtime["current"]
        if effective in group:
            if label:
                on = on_models.setdefault(label.casefold(), {})
                key = _label(effective, names)
                on[key] = on.get(key, 0) + 1
            continue
        counts["off_model"] += 1
        if locked:
            when = "locked"
        elif pinned:
            when = "pinned"
        elif runtime["queued"] == wanted:
            when = "after_running_turn"
        elif pending_apply:
            when = "next_check_in"
        else:
            when = "next_turn"
        listed.append(
            {
                "session_id": session_id,
                "project_id": payload.get("engagement_id"),
                "project_name": project_name,
                "title": payload.get("title") or "Goal",
                "goal_status": status,
                "stage": label,
                "from": _label(runtime["current"], names),
                "to": _label(wanted, names),
                "when": when,
                "pinned": pinned,
                "locked": locked,
                "pinned_by": by,
                "routing_status": state.get("status"),
            }
        )
    for entry in catalog:
        entry["goals"] = stage_goals.get(entry["label"].casefold(), 0)
        entry["on_models"] = [
            {"label": key, "goals": count}
            for key, count in sorted(
                on_models.get(entry["label"].casefold(), {}).items(),
                key=lambda item: -item[1],
            )
        ]
    return listed, counts


def _label(runtime: dict[str, Any], names: dict[tuple[str, str], str]) -> str:
    profile = names.get(
        (str(runtime.get("backend")), str(runtime.get("profile_id"))),
        runtime.get("profile_id") or runtime.get("backend") or "unknown",
    )
    return f"{profile} / {runtime.get('model') or 'default model'}"


def _template_present(data_root: Path | None) -> bool | None:
    if data_root is None:
        return None
    from .butler_instructions import ButlerInstructionsError, read_butler_instructions

    try:
        loaded = read_butler_instructions(data_root)
    except ButlerInstructionsError:  # diagnostic-expected: shown as unknown
        return None
    return bool(loaded and _TEMPLATE_PATTERN.search(loaded.text))


async def goal_models_snapshot(
    store: NebulaStore, data_root: Path | None
) -> dict[str, Any]:
    from .butler_recovery import GLOBAL_STATE_ID, check_interval
    from .goal_runtime_routing import RoutingConfigError, load_routing_policy

    models = await read_goal_models(store)
    saved = saved_rows(models)
    default, stages = _rows(saved)
    pending_apply = models is not None and models.applied != saved
    names = await _profile_names(store)
    try:
        environment = load_routing_policy() is not None
    except RoutingConfigError:  # diagnostic-expected: an invalid env policy still wins
        environment = True
    catalog = await _stage_catalog(store)
    try:
        saved_policy = policy_from_rows(default, stages)
    except ValueError:  # diagnostic-expected: shown rows are re-validated on save
        saved_policy = None
    goals, counts = await _goal_rows(store, saved_policy, pending_apply, names, catalog)
    state = await store.find_entity(ButlerGlobalState, "id", GLOBAL_STATE_ID)
    next_check = (
        state.last_periodic_at + check_interval(state)
        if state and state.last_periodic_at
        else None
    )
    return {
        **saved,
        "bulk_check_in_tool_calls": bulk_check_in_threshold(models),
        "revision": models.revision if models else 0,
        "saved_at": models.saved_at if models else None,
        "applied_at": models.applied_at if models else None,
        "pending_apply": pending_apply,
        "environment_policy": environment,
        "next_check_at": next_check,
        "stage_catalog": catalog,
        "goals": goals,
        "counts": counts,
        "template": TEMPLATE,
        "template_in_butler_md": _template_present(data_root),
        "preview": render_rows(default, stages, names),
    }


async def save_goal_models(
    store: NebulaStore, data_root: Path | None, request: GoalModelsUpdate
) -> dict[str, Any]:
    stages = [
        row.model_copy(update={"stage": " ".join(row.stage.split())})
        for row in request.stages
    ]
    await validate_rows(store, request.default, stages)
    changes: dict[str, Any] = {
        "default": request.default,
        "stages": stages,
        "saved_at": utc_now(),
    }
    if request.bulk_check_in_tool_calls is not None:
        # Takes effect at once: it is a signal, not routing.
        changes["bulk_check_in_tool_calls"] = request.bulk_check_in_tool_calls
    async with store.transaction(immediate=True) as transaction:
        row = await transaction.session.get(EntityRow, GOAL_MODELS_ID)
        current = decode_stored(ButlerGoalModels, row.payload) if row else None
        if (current.revision if current else 0) != request.expected_revision:
            raise GoalModelsConflict("Goal models changed elsewhere; reload before saving")
        if current is None:
            await transaction.add(ButlerGoalModels(id=GOAL_MODELS_ID, **changes))
        else:
            await transaction.update(
                ButlerGoalModels, current.id, changes, expected_revision=current.revision
            )
    return await goal_models_snapshot(store, data_root)


class GoalModelsConflict(ValueError):
    """The setting changed after the caller loaded it."""


__all__ = [
    "GOAL_MODELS_ID",
    "TEMPLATE",
    "GoalModelsConflict",
    "GoalModelsError",
    "GoalModelsUpdate",
    "SUBAGENT_TIER_GUIDANCE",
    "apply_saved_goal_models",
    "bulk_check_in_threshold",
    "applied_policy",
    "default_goal_runtime",
    "expand_goal_models",
    "goal_models_snapshot",
    "policy_from_rows",
    "save_goal_models",
]
