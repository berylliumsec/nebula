"""The operator's Independent reviewer setting.

Before Butler closes a goal, Core's independent reviewer checks the goal's
completion proposal and evidence (butler_independent_review.py). This setting
lists, per Work stage label, the reviewers Core tries in order, picked from
the harness and provider profiles already set up:

* a stage row with reviewers applies to goals at that stage; every other goal
  uses the Any stage row;
* Core reads the setting on every review, so a saved change needs no restart
  and no check-in;
* a reviewer that cannot run (usage limit, no credits, held or removed
  profile, a failure before a verdict) is skipped and the next one reviews.
  A verdict is final: Core never asks another reviewer to overturn it;
* with nothing saved, Core keeps using ``NEBULA_BUTLER_REVIEW_*`` from its
  environment, as before this setting existed.

Each review appends its stage, reviewer and skipped reviewers to Butler's
supervisor audit log; the snapshot reads the recent ones from there.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .butler_goal_models import (
    CYBER_LABELS,
    GoalModelsError,
    _profile_names,
    _stage_catalog,
    _validate_runtime,
)
from .database import EntityRow
from .domain import (
    ButlerReviewerModels,
    ChatSession,
    GoalModelRuntime,
    ReviewerRow,
    ReviewerRuntime,
    utc_now,
)
from .storage import NebulaStore
from .stored_entities import decode_stored

REVIEWER_MODELS_ID = "butler-reviewer-models"
AUDIT_TAIL_BYTES = 2 * 1024 * 1024
RECENT_WINDOW = timedelta(hours=24)


class ReviewerModelsUpdate(BaseModel):
    default: ReviewerRow | None = None
    stages: list[ReviewerRow] = Field(default_factory=list, max_length=64)
    expected_revision: int = Field(ge=0)


class ReviewerModelsError(ValueError):
    """The saved rows name a reviewer Core cannot use."""


class ReviewerModelsConflict(ValueError):
    """The setting changed after the caller loaded it."""


async def read_reviewer_models(store: NebulaStore) -> ButlerReviewerModels | None:
    return await store.find_entity(ButlerReviewerModels, "id", REVIEWER_MODELS_ID)


def _normal(label: str) -> str:
    return " ".join(label.split()).casefold()


def reviewers_for_stage(
    models: ButlerReviewerModels | None, stage: str | None
) -> list[ReviewerRuntime]:
    """The reviewers a goal at ``stage`` gets; empty means none are saved."""

    if models is None:
        return []
    if stage:
        for row in models.stages:
            if row.reviewers and _normal(row.stage) == _normal(stage):
                return list(row.reviewers)
    return list(models.default.reviewers) if models.default else []


async def goal_stage(store: NebulaStore, session: ChatSession) -> str | None:
    """The goal chat's Work stage label, or None."""

    from .chat_work_stage import work_stages_for_chats

    async with store.database.session() as database:
        found = await work_stages_for_chats(
            database, [session.id], [session.engagement_id or ""]
        )
    entry = found.get(session.id)
    return str(entry["label"]) if entry else None


# --------------------------------------------------------------------------
# Validation and labels
# --------------------------------------------------------------------------


async def validate_rows(
    store: NebulaStore, default: ReviewerRow | None, stages: list[ReviewerRow]
) -> None:
    seen: set[str] = set()
    for row in stages:
        if not _normal(row.stage):
            raise ReviewerModelsError("every stage row needs a stage label")
        if _normal(row.stage) in seen:
            raise ReviewerModelsError(f"stage {row.stage!r} is listed twice")
        seen.add(_normal(row.stage))
    for name, row in [("Any stage", default), *[(r.stage, r) for r in stages]]:
        if row is None:
            continue
        listed: set[tuple[str, str, str, str | None]] = set()
        for index, reviewer in enumerate(row.reviewers, start=1):
            try:
                await _validate_runtime(
                    store,
                    GoalModelRuntime(
                        backend=reviewer.backend,
                        profile_id=reviewer.profile_id,
                        model=reviewer.model,
                        cyber_access_program=reviewer.cyber_access_program,
                    ),
                    f"{name} reviewer {index}",
                )
            except GoalModelsError as exc:
                raise ReviewerModelsError(str(exc)) from exc
            key = (reviewer.backend, reviewer.profile_id, reviewer.model, reviewer.cyber_access_program)
            if key in listed:
                raise ReviewerModelsError(f"{name}: {reviewer.model} is listed twice")
            listed.add(key)


def describe_reviewer(
    reviewer: ReviewerRuntime | dict[str, Any], names: dict[tuple[str, str], str]
) -> str:
    item = (
        reviewer.model_dump(mode="json")
        if isinstance(reviewer, ReviewerRuntime)
        else reviewer
    )
    profile = names.get(
        (str(item.get("backend")), str(item.get("profile_id"))),
        str(item.get("profile_id") or item.get("backend") or "unknown"),
    )
    program = item.get("cyber_access_program")
    return f"{profile} / {item.get('model')}" + (
        f" / {CYBER_LABELS[program]}" if program else ""
    )


def render_reviewer_lines(
    models: ButlerReviewerModels | None, names: dict[tuple[str, str], str]
) -> list[str]:
    """``{{nebula.goal_models}}`` lines naming each stage's reviewers."""

    if models is None:
        return []
    rows = [("Any stage", models.default), *[(r.stage, r) for r in models.stages]]
    lines = [
        f"- {label}: "
        + ", then ".join(describe_reviewer(item, names) for item in row.reviewers)
        for label, row in rows
        if row is not None and row.reviewers
    ]
    if not lines:
        return []
    return [
        "",
        "Independent reviewers (Core tries them in order; a reviewer that "
        "cannot run is skipped):",
        *lines,
    ]


def environment_reviewer(environ: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The ``NEBULA_BUTLER_REVIEW_*`` reviewer Core falls back to, if any."""

    from .butler_supervisor_policy import load_policy

    policy = load_policy(environ)
    if policy.review_harness_profile_id:
        return {
            "backend": "harness",
            "profile_id": policy.review_harness_profile_id,
            "model": policy.review_model,
        }
    if policy.review_provider_id:
        return {
            "backend": "provider",
            "profile_id": policy.review_provider_id,
            "model": policy.review_model,
        }
    return None


# --------------------------------------------------------------------------
# Recent reviews (from Butler's supervisor audit log)
# --------------------------------------------------------------------------


def _audit_tail(path: Path) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - AUDIT_TAIL_BYTES))
            data = handle.read()
    except OSError:  # diagnostic-expected: no audit log yet means no reviews
        return []
    entries: list[dict[str, Any]] = []
    for line in data.splitlines():
        if b'"independent_review"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:  # diagnostic-expected: a torn first line is skipped
            continue
        if isinstance(entry, dict) and entry.get("tool") == "independent_review":
            entries.append(entry)
    return entries


def recent_reviews(path: Path, now: datetime | None = None) -> dict[str, Any]:
    """The last review and per-stage counts for the past day."""

    now = now or datetime.now(UTC)
    entries = []
    for entry in _audit_tail(path):
        try:
            at = datetime.fromisoformat(str(entry.get("at")))
        except ValueError:  # diagnostic-expected: an unparseable time is skipped
            continue
        if now - at <= RECENT_WINDOW:
            entries.append({**entry, "_at": at})
    stages: dict[str, dict[str, Any]] = {}
    for entry in entries:
        key = _normal(str(entry.get("stage") or ""))
        stats = stages.setdefault(
            key,
            {
                "stage": entry.get("stage") or "",
                "reviews": 0,
                "verdicts": {},
                "unavailable": 0,
                "skipped": 0,
            },
        )
        verdict = entry.get("verdict")
        if verdict:
            stats["reviews"] += 1
            stats["verdicts"][verdict] = stats["verdicts"].get(verdict, 0) + 1
        else:
            stats["unavailable"] += 1
        stats["skipped"] += len(entry.get("skipped") or [])
    last = max(entries, key=lambda item: item["_at"], default=None)
    return {
        "last": (
            {
                "at": last["_at"].isoformat(),
                "goal_id": last.get("goal_id"),
                "stage": last.get("stage"),
                "verdict": last.get("verdict"),
                "reviewer": last.get("reviewer"),
                "skipped": last.get("skipped") or [],
            }
            if last
            else None
        ),
        "stages": list(stages.values()),
    }


# --------------------------------------------------------------------------
# Snapshot and save
# --------------------------------------------------------------------------


def _saved(models: ButlerReviewerModels | None) -> dict[str, Any]:
    if models is None:
        return {"default": None, "stages": []}
    return {
        "default": models.default.model_dump(mode="json") if models.default else None,
        "stages": [row.model_dump(mode="json") for row in models.stages],
    }


def _has_reviewers(models: ButlerReviewerModels | None) -> bool:
    if models is None:
        return False
    rows = [models.default, *models.stages]
    return any(row is not None and row.reviewers for row in rows)


async def reviewer_models_snapshot(store: NebulaStore) -> dict[str, Any]:
    from .butler_supervisor_policy import load_policy

    models = await read_reviewer_models(store)
    names = await _profile_names(store)
    environment = environment_reviewer()
    recent = recent_reviews(load_policy().audit_log)
    for item in [recent["last"]] if recent["last"] else []:
        if isinstance(item.get("reviewer"), dict):
            item["reviewer_label"] = describe_reviewer(item["reviewer"], names)
        for skip in item["skipped"]:
            if isinstance(skip, dict) and isinstance(skip.get("reviewer"), dict):
                skip["reviewer_label"] = describe_reviewer(skip["reviewer"], names)
    return {
        **_saved(models),
        "revision": models.revision if models else 0,
        "saved_at": models.saved_at if models else None,
        "source": (
            "settings"
            if _has_reviewers(models)
            else "environment"
            if environment
            else "none"
        ),
        "environment": (
            {**environment, "label": describe_reviewer(environment, names)}
            if environment
            else None
        ),
        "stage_catalog": await _stage_catalog(store),
        "recent": recent,
    }


async def save_reviewer_models(
    store: NebulaStore, request: ReviewerModelsUpdate
) -> dict[str, Any]:
    stages = [
        row.model_copy(update={"stage": " ".join(row.stage.split())})
        for row in request.stages
        if row.reviewers
    ]
    await validate_rows(store, request.default, stages)
    changes = {"default": request.default, "stages": stages, "saved_at": utc_now()}
    async with store.transaction(immediate=True) as transaction:
        row = await transaction.session.get(EntityRow, REVIEWER_MODELS_ID)
        current = decode_stored(ButlerReviewerModels, row.payload) if row else None
        if (current.revision if current else 0) != request.expected_revision:
            raise ReviewerModelsConflict(
                "Reviewers changed elsewhere; reload before saving"
            )
        if current is None:
            await transaction.add(ButlerReviewerModels(id=REVIEWER_MODELS_ID, **changes))
        else:
            await transaction.update(
                ButlerReviewerModels,
                current.id,
                changes,
                expected_revision=current.revision,
            )
    return await reviewer_models_snapshot(store)


__all__ = [
    "REVIEWER_MODELS_ID",
    "ReviewerModelsConflict",
    "ReviewerModelsError",
    "ReviewerModelsUpdate",
    "environment_reviewer",
    "goal_stage",
    "read_reviewer_models",
    "recent_reviews",
    "render_reviewer_lines",
    "reviewer_models_snapshot",
    "reviewers_for_stage",
    "save_reviewer_models",
]
