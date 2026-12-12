"""Butler check-ins: every finished Butler check's result, across projects.

The operator otherwise reads check results one Butler chat at a time. This
read lists the same checks that post a summary to the main Butler chat
(``butler_check_summary``), newest first, so Butler mode can show them in one
place. Nothing new is stored: each row is a finished ``ButlerRecoveryCase``.

A case is a check-in when it is finished (``finished_at`` set, terminal
status) and its summary was posted, or would have been: ``summary_post`` is
``queued``, or ``skipped`` only because the summary queue was full, or the
case predates ``summary_post`` and ran an investigation. Checks Core decided
not to post (``not_run``, ``no_change``, ``no_summary_or_decision``) are left
out, exactly as they are left out of the Butler chat.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import TypeAdapter
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from .butler_check_summary import GLOBAL_SIGNAL, TERMINAL_STATUSES, chat_url
from .conditional_reads import conditional, content_etag
from .database import EntityRow
from .domain import (
    ButlerRecoveryCase,
    ChatMessage,
    ChatSession,
    ChatTurn,
    Engagement,
    EngagementStatus,
    utc_now,
)
from .stored_entities import decode_stored
from .storage import NebulaStore

CheckInStatus = Literal["needs_attention", "uncertain", "resolved", "cancelled"]
WINDOW_DAYS = (1, 7, 30)
RESULT_CHARACTERS = 240
SUMMARY_CHARACTERS = 6_000


def _payload_text(*path: str) -> Any:
    value: Any = EntityRow.payload
    for key in path:
        value = value[key]
    return value.as_string()


def _posted() -> Any:
    """SQL: the case's summary was posted, or would have been."""

    state = _payload_text("summary_post", "state")
    reason = _payload_text("summary_post", "reason")
    ran = or_(
        func.coalesce(_payload_text("check_summary"), "") != "",
        _payload_text("investigation_session_id").is_not(None),
    )
    return or_(
        state == "queued",
        and_(state == "skipped", reason == "queue_full"),
        and_(EntityRow.payload["summary_post"].as_string().is_(None), ran),
    )


def _visible_projects() -> Any:
    return (
        select(EntityRow.id)
        .where(
            EntityRow.kind == Engagement.entity_kind,
            func.coalesce(EntityRow.payload["status"].as_string(), "")
            != EngagementStatus.ARCHIVED.value,
        )
        .scalar_subquery()
    )


def _iso(value: Any) -> str:
    return str(TypeAdapter(type(value)).dump_python(value, mode="json"))


def result_line(case: ButlerRecoveryCase) -> str:
    """The first meaningful line of Butler's reply, else Core's outcome."""

    for line in case.check_summary.splitlines():
        cleaned = line.strip().lstrip("#>*-•–— ").strip().strip("*_`").strip()
        if cleaned and not cleaned.startswith("|"):
            return _clip(cleaned, RESULT_CHARACTERS)
    return _clip(case.outcome.strip(), RESULT_CHARACTERS)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def butler_checkins_router(store: NebulaStore) -> APIRouter:
    router = APIRouter(tags=["butler"])

    @router.get("/butler/check-ins", response_model=None)
    async def list_butler_checkins(
        request: Request,
        response: Response,
        project_id: str | None = Query(default=None, max_length=200),
        status: list[CheckInStatus] = Query(default_factory=list, max_length=4),
        days: int = Query(default=7),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> Any:
        """The live scheduled check and finished checks that posted a summary.

        ``days`` (1, 7 or 30) bounds the window by finish time; ``project_id``
        narrows it to one project; ``status`` (repeatable) to some results.
        ``counts`` gives each result's total in the window and project scope,
        ignoring ``status``, so the filter chips and the tab badge stay exact.
        Archived projects are left out. The live Nebula-wide check is
        independent of the finished history filters and counts.
        """

        response.headers["Cache-Control"] = "no-store"
        window = days if days in WINDOW_DAYS else 7
        cutoff = _iso(utc_now() - timedelta(days=window))
        finished = _payload_text("finished_at")
        case_status = _payload_text("status")
        scope = [
            EntityRow.kind == ButlerRecoveryCase.entity_kind,
            EntityRow.engagement_id.in_(_visible_projects()),
            case_status.in_(TERMINAL_STATUSES),
            finished.is_not(None),
            finished >= cutoff,
            _posted(),
        ]
        if project_id:
            scope.append(EntityRow.engagement_id == project_id)
        project = aliased(EntityRow)
        async with store.database.session() as database:
            running = (
                await database.execute(
                    select(
                        EntityRow.id,
                        EntityRow.engagement_id,
                        case_status,
                        _payload_text("started_at"),
                        _payload_text("investigation_session_id"),
                    )
                    .where(
                        EntityRow.kind == ButlerRecoveryCase.entity_kind,
                        EntityRow.engagement_id.in_(_visible_projects()),
                        _payload_text("signal") == GLOBAL_SIGNAL,
                        case_status.in_(("investigating", "verifying")),
                        _payload_text("started_at").is_not(None),
                        finished.is_(None),
                    )
                    .order_by(_payload_text("started_at").desc(), EntityRow.id.desc())
                    .limit(1)
                )
            ).first()
            counted = {
                str(name): int(total)
                for name, total in await database.execute(
                    select(case_status, func.count())
                    .where(*scope)
                    .group_by(case_status)
                )
            }
            wanted = [*scope]
            if status:
                wanted.append(case_status.in_(status))
            total = int(
                (
                    await database.execute(select(func.count()).where(*wanted))
                ).scalar_one()
            )
            rows = list(
                await database.execute(
                    select(EntityRow.payload, project.payload["name"].as_string())
                    .join(
                        project,
                        and_(
                            project.id == EntityRow.engagement_id,
                            project.kind == Engagement.entity_kind,
                        ),
                    )
                    .where(*wanted)
                    .order_by(finished.desc(), EntityRow.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            )
            cases = [
                (decode_stored(ButlerRecoveryCase, payload), str(name or ""))
                for payload, name in rows
            ]
            source_ids = {
                item.source_session_id for item, _ in cases if item.source_session_id
            }
            titles: dict[str, str] = {}
            if source_ids:
                titles = {
                    str(session_id): str(title or "")
                    for session_id, title in await database.execute(
                        select(
                            EntityRow.id, EntityRow.payload["title"].as_string()
                        ).where(
                            EntityRow.kind == ChatSession.entity_kind,
                            EntityRow.id.in_(source_ids),
                            EntityRow.payload["metadata"]["archived_at"]
                            .as_string()
                            .is_(None),
                        )
                    )
                }
            pending_turn_ids = {
                target["turn_id"]
                for item, _ in cases
                for target in item.dialogue_pending_turns
            }
            saved_replies = {}
            if pending_turn_ids:
                message = aliased(EntityRow)
                saved_replies = {
                    (turn_id, project_id, session_id): datetime.fromisoformat(saved_at)
                    for turn_id, project_id, session_id, saved_at in await database.execute(
                        select(
                            EntityRow.id,
                            EntityRow.engagement_id,
                            _payload_text("session_id"),
                            message.payload["created_at"].as_string(),
                        )
                        .join(message, message.id == _payload_text("final_message_id"))
                        .where(
                            EntityRow.kind == ChatTurn.entity_kind,
                            EntityRow.id.in_(pending_turn_ids),
                            _payload_text("status") == "complete",
                            message.kind == ChatMessage.entity_kind,
                            message.engagement_id == EntityRow.engagement_id,
                            message.payload["session_id"].as_string() == _payload_text("session_id"),
                            message.payload["role"].as_string() == "assistant",
                            message.payload["metadata"]["kind"].as_string().is_(None),
                            message.payload["metadata"]["retracted_at"].as_string().is_(None),
                        )
                    )
                }
        items = []
        for item, name in cases:
            source = item.source_session_id
            checklist = item.goal_checklist
            exempted = set(item.goal_checklist_exempted_ids)
            late_replies = sum(
                saved_at > item.finished_at
                for target in item.dialogue_pending_turns
                if item.finished_at is not None
                and (saved_at := saved_replies.get(
                    (target["turn_id"], target["project_id"], target["session_id"])
                )) is not None
            )
            outcome = item.outcome.strip()
            if late_replies:
                arrival = (
                    "The main agent replied after this check closed."
                    if late_replies == 1
                    else f"{late_replies} main-agent replies arrived after this check closed."
                )
                outcome = f"{arrival} {outcome}".strip()
            items.append(
                {
                    "id": item.id,
                    "project": {"id": item.engagement_id, "name": name},
                    "scope": "nebula" if item.signal == GLOBAL_SIGNAL else "project",
                    "signal": item.signal,
                    "trigger": item.trigger,
                    "status": item.status,
                    "title": item.summary,
                    "result": result_line(item),
                    "summary": _clip(item.check_summary.strip(), SUMMARY_CHARACTERS),
                    "outcome": _clip(outcome, 500),
                    "goal_coverage": (
                        {
                            "projects": [
                                {"id": row["project_id"], "name": row["name"]}
                                for row in item.goal_checklist_projects
                            ],
                            "total": len(checklist),
                            "reviewed": sum(row.get("review") is not None for row in checklist),
                            "held_excluded": item.held_goal_count + len(exempted),
                            "unprioritized_excluded": item.unprioritized_goal_count,
                            "missing_goal_ids": [
                                row["goal_id"] for row in checklist
                                if row.get("review") is None and row["goal_id"] not in exempted
                            ],
                            "goals": [
                                {
                                    **row,
                                    "exempted": row["goal_id"] in exempted,
                                }
                                for row in checklist
                            ],
                        }
                        if item.signal == GLOBAL_SIGNAL
                        and item.goal_checklist_started_at is not None
                        else None
                    ),
                    "finished_at": item.finished_at,
                    "check_session_id": item.investigation_session_id,
                    "check_url": chat_url(
                        item.engagement_id, item.investigation_session_id
                    )
                    if item.investigation_session_id
                    else None,
                    "source_session": {"id": source, "title": titles[source]}
                    if source and source in titles
                    else None,
                }
            )
        counts = {value: counted.get(value, 0) for value in TERMINAL_STATUSES}
        body = {
            "running_check": {
                "id": running[0],
                "project_id": running[1],
                "status": running[2],
                "started_at": running[3],
                "check_session_id": running[4],
            } if running else None,
            "items": items,
            "counts": {"all": sum(counts.values()), **counts},
            "total": total,
            "offset": offset,
            "limit": limit,
            "days": window,
        }
        if unchanged := conditional(
            request, response, content_etag("butler-check-ins", body)
        ):
            return unchanged
        return body

    return router
