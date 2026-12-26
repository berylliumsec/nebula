"""Host units that write one project's rows never deadlock on its counter.

Every write of a project's rows also advances its checkpoint generation. On
2026-12-26 placing a hold failed with a PostgreSQL deadlock while a released
goal's turn was being saved: one unit held the counter and wanted the goal,
the other held the goal and wanted the counter.
"""

import asyncio

import pytest
from sqlalchemy import text

from nebula.v3.database import Database, PoolSettings
from nebula.v3.domain import ChatGoal, ChatSession, Engagement
from nebula.v3.storage import ConflictError, NebulaStore
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("location", ["postgresql"], indirect=True)
@pytest.mark.parametrize("second", ["update", "get_locked"])
async def test_units_writing_the_same_rows_take_turns(location, second):
    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    store = NebulaStore(database)
    try:
        await store.create(Engagement(id="project", name="Project"))
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Goal chat",
                provider_profile_id="provider",
                model="model",
            )
        )
        goal = await store.create(
            ChatGoal(
                engagement_id="project",
                session_id="session",
                objective="Inspect",
                completion_criteria=["Done"],
            )
        )
        hold_backend: asyncio.Future[int] = asyncio.get_running_loop().create_future()

        async def hold() -> None:
            async with store.transaction() as unit:
                hold_backend.set_result(
                    await unit.session.scalar(text("SELECT pg_backend_pid()"))
                )
                if second == "get_locked":
                    await unit.get_locked(ChatGoal, goal.id)
                await unit.update(ChatGoal, goal.id, {"objective": "Held"})

        async with store.transaction() as start:
            # A turn start: the chat first, the goal last.
            await start.update(ChatSession, "session", {"title": "Started"})
            holding = asyncio.create_task(hold())
            backend = await hold_backend
            async with asyncio.timeout(10):
                async with database.engine.connect() as observer:
                    while not await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid))"),
                        {"pid": backend},
                    ):
                        await asyncio.sleep(0.01)
            await start.update(ChatGoal, goal.id, {"objective": "Started"})
        if second == "get_locked":
            await holding
            assert (await store.get(ChatGoal, goal.id)).objective == "Held"
        else:
            # It read the goal before its turn came, so its caller reads again.
            with pytest.raises(ConflictError):
                await holding
            assert (await store.get(ChatGoal, goal.id)).objective == "Started"
    finally:
        await database.dispose()
