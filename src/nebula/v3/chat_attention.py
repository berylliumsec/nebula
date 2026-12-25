"""Operator actions blocking ordinary chats, across every project.

Read from the shared database, so listing them never starts a project worker.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from .chat_subagents import is_subagent_session
from .domain import (
    Approval,
    ApprovalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    EngagementStatus,
    HarnessInteraction,
    HarnessInteractionStatus,
    HarnessTurn,
    HarnessTurnOrigin,
    NebulaModel,
    ToolCallOrigin,
)
from .storage import NebulaStore, NotFoundError


class ChatAttentionItem(NebulaModel):
    kind: Literal["approval", "question"]
    action_id: str
    engagement_id: str
    engagement_name: str
    session_id: str
    session_title: str
    requested_at: datetime


async def pending_chat_attention(store: NebulaStore) -> list[ChatAttentionItem]:
    """Every pending approval and question of an open chat, newest first."""

    items: list[ChatAttentionItem] = []
    sessions: dict[str, ChatSession | None] = {}
    projects: dict[str, Engagement | None] = {}

    async def target(
        session_id: str | None, turn_id: str | None
    ) -> tuple[ChatSession, Engagement] | None:
        if not session_id or not turn_id:
            return None
        if session_id not in sessions:
            try:
                sessions[session_id] = await store.get(ChatSession, session_id)
            except NotFoundError:
                # diagnostic-expected: a deleted chat has no pending action to open.
                sessions[session_id] = None
        session = sessions[session_id]
        if (
            not session
            or session.metadata.get("temporary_assistant") is True
            or session.metadata.get("side_chat") is True
            or is_subagent_session(session)
        ):
            return None
        if session.engagement_id not in projects:
            try:
                projects[session.engagement_id] = await store.get(
                    Engagement, session.engagement_id
                )
            except NotFoundError:
                # diagnostic-expected: a deleted project has no pending action to open.
                projects[session.engagement_id] = None
        project = projects[session.engagement_id]
        if not project or project.status == EngagementStatus.ARCHIVED:
            return None
        try:
            turn = await store.get(ChatTurn, turn_id)
        except NotFoundError:
            # diagnostic-expected: the turn may disappear after the pending-action scan.
            return None
        if (
            turn.session_id != session.id
            or turn.engagement_id != project.id
            or turn.status != ChatTurnStatus.WAITING_APPROVAL
        ):
            return None
        return session, project

    for approval in await store.find_entities(
        Approval,
        {
            "status": ApprovalStatus.PENDING.value,
            "origin": ToolCallOrigin.CHAT.value,
        },
    ):
        resolved = await target(approval.chat_session_id, approval.chat_turn_id)
        if not resolved:
            continue
        session, project = resolved
        items.append(
            ChatAttentionItem(
                kind="approval",
                action_id=approval.id,
                engagement_id=project.id,
                engagement_name=project.name,
                session_id=session.id,
                session_title=session.title,
                requested_at=approval.requested_at,
            )
        )

    for interaction in await store.find_entities(
        HarnessInteraction,
        {
            "status": HarnessInteractionStatus.PENDING.value,
            "origin": HarnessTurnOrigin.CHAT.value,
        },
    ):
        if not interaction.chat_session_id:
            continue
        try:
            harness_turn = await store.get(HarnessTurn, interaction.harness_turn_id)
        except NotFoundError:
            # diagnostic-expected: the harness turn may disappear after the pending-action scan.
            continue
        resolved = await target(interaction.chat_session_id, harness_turn.chat_turn_id)
        if not resolved:
            continue
        session, project = resolved
        items.append(
            ChatAttentionItem(
                kind="question",
                action_id=interaction.id,
                engagement_id=project.id,
                engagement_name=project.name,
                session_id=session.id,
                session_title=session.title,
                requested_at=interaction.created_at,
            )
        )

    items.sort(key=lambda item: (item.requested_at, item.action_id), reverse=True)
    return items
