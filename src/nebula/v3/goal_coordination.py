"""Operator-owned coordination membership for independent goal chats."""

from __future__ import annotations

from uuid import uuid4

from pydantic import BaseModel, Field

from .domain import (
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    Engagement,
    GoalCoordinationGroup,
)
from .storage import ConflictError, NebulaStore, NotFoundError


class CoordinationSelection(BaseModel):
    session_ids: list[str] = Field(min_length=2, max_length=50)


def group_for_session(
    project: Engagement, session_id: str
) -> GoalCoordinationGroup | None:
    return next(
        (
            group
            for group in project.goal_coordination
            if session_id in group.session_ids
        ),
        None,
    )


async def coordination_enabled(store: NebulaStore, session: ChatSession | None) -> bool:
    if session is None:
        return False
    with store.database.read_only():
        project = await store.get(Engagement, session.engagement_id)
    return group_for_session(project, session.id) is not None


async def set_coordination(
    store: NebulaStore,
    project_id: str,
    selection: CoordinationSelection,
) -> GoalCoordinationGroup:
    from .chat_agent_messages import AgentMessageService

    ids = sorted(set(selection.session_ids))
    if len(ids) != len(selection.session_ids):
        raise ConflictError("Select at least two distinct goals in the same project.")
    async with store.transaction(immediate=True) as transaction:
        project = await transaction.lock_project(project_id)
        for group in project.goal_coordination:
            if group.session_ids == ids:
                return group
            if set(ids).intersection(group.session_ids):
                raise ConflictError(
                    "A selected goal already belongs to a coordination group."
                )
        for session_id in ids:
            session = await store.get(ChatSession, session_id)
            if session.engagement_id != project_id or not AgentMessageService._eligible(
                session
            ):
                raise NotFoundError("A selected goal is unavailable in this project.")
        goals = await store.find_entities(
            ChatGoal, {"session_id": ids}, engagement_id=project_id
        )
        eligible = {
            goal.session_id
            for goal in goals
            if goal.status
            in {ChatGoalStatus.RUNNING, ChatGoalStatus.PAUSED, ChatGoalStatus.BLOCKED}
        }
        if eligible != set(ids):
            raise ConflictError(
                "Select running, paused, or blocked goals in this project."
            )
        group = GoalCoordinationGroup(id=str(uuid4()), session_ids=ids)
        await transaction.update(
            Engagement,
            project_id,
            {"goal_coordination": [*project.goal_coordination, group]},
            expected_revision=project.revision,
        )
        return group


async def clear_coordination(
    store: NebulaStore, project_id: str, group_id: str
) -> None:
    async with store.transaction(immediate=True) as transaction:
        project = await transaction.lock_project(project_id)
        groups = [group for group in project.goal_coordination if group.id != group_id]
        if len(groups) != len(project.goal_coordination):
            await transaction.update(
                Engagement,
                project_id,
                {"goal_coordination": groups},
                expected_revision=project.revision,
            )
