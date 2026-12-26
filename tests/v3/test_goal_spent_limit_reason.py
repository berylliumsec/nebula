"""A pause that asks for a resume names the spent limit that would refuse it."""

from types import SimpleNamespace

import pytest

from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import GoalCreate, GoalWrite
from nebula.v3.domain import ChatGoal, ChatTokenUsage
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_chat_goals import setup_goal

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("limit", "used", "named"),
    [
        ({"step_budget": 3}, {"current_step": 3}, "step"),
        (
            {"token_budget": 90},
            {"usage": ChatTokenUsage(input_tokens=90, total_tokens=90)},
            "token",
        ),
        ({"time_budget_seconds": 1800}, {"elapsed_seconds": 1800}, "active-time"),
        ({"step_budget": 4}, {"current_step": 3}, None),
    ],
)
async def test_a_failed_response_on_a_spent_limit_says_to_raise_it(
    tmp_path, limit, used, named
):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session", GoalCreate(objective="Check", completion_criteria=["Done"], **limit)
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    await store.update(ChatGoal, running.id, used)
    reason = "Response failed. Review the error, then resume the goal."
    paused = await ChatService._pause_running_session_goal(
        SimpleNamespace(store=store), "session", reason
    )
    assert paused.blocked_reason == reason + (
        f" Goal {named} budget is exhausted: raise that limit before resuming."
        if named
        else ""
    )
