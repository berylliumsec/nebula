"""A conversation's or work item's newest records are found through an index.

Matching the JSON payload instead walked every record of the kind in the
project while the worker held the lock all of the project's writes wait for.
"""

from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, insert, select
from sqlalchemy.dialects import postgresql, sqlite

from nebula.v3.database import Database, EntityRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import (
    ChatGoal,
    ChatTurn,
    HarnessTurn,
    ToolCall,
    WorkUpdate,
    utc_now,
)
from nebula.v3.query_predicates import payload_lookup
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

CHAT = "ix_entities_kind_chat_session_created"
LOOKUPS = [
    (HarnessTurn, "chat_session_id", CHAT),
    (ToolCall, "chat_session_id", CHAT),
    (ChatTurn, "session_id", CHAT),
    (ChatGoal, "session_id", CHAT),
    (WorkUpdate, "item_id", "ix_entities_work_update_item"),
    (WorkUpdate, "source_session_id", "ix_entities_work_update_source"),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def store(location):
    store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
    await store.database.bootstrap()
    yield store
    await store.event_history.close()
    await store.database.dispose()


async def test_newest_first_lookups_use_their_index(store, location):
    stamp = utc_now()
    await store.create_many(
        [
            WorkUpdate(
                id=f"update-{index:04d}",
                engagement_id="project",
                item_id=f"item-{index % 100}",
                source_session_id=f"chat-{index % 50}",
                summary="synthetic",
                status="in_progress",
                actor_kind="agent",
                actor_id="agent",
                created_at=stamp + timedelta(seconds=index),
                updated_at=stamp + timedelta(seconds=index),
            )
            for index in range(600)
        ]
    )
    found = await store.find_entities(
        WorkUpdate,
        {"item_id": "item-7"},
        engagement_id="project",
        newest_first=True,
        limit=2,
    )
    assert [item.id for item in found] == ["update-0507", "update-0407"]
    assert (
        len(await store.find_entities(WorkUpdate, {"source_session_id": "chat-7"}))
        == 12
    )

    engine = create_engine(Database._normalize_sync_url(location))
    is_sqlite = engine.dialect.name == "sqlite"
    try:
        with engine.begin() as connection:
            # Enough rows of each chat kind that the planner has a real choice.
            connection.execute(
                insert(EntityRow),
                [
                    {
                        "id": f"{model.entity_kind}-{index}",
                        "kind": model.entity_kind,
                        "engagement_id": "project",
                        "chat_session_id": f"chat-{index % 100}",
                        "revision": 1,
                        "payload": {},
                        "created_at": stamp + timedelta(seconds=index),
                        "updated_at": stamp + timedelta(seconds=index),
                    }
                    for model, _field, index_name in LOOKUPS
                    if index_name == CHAT
                    for index in range(600)
                ],
            )
        with engine.connect() as connection:
            connection.exec_driver_sql("ANALYZE entities")
            if not is_sqlite:
                # A generic plan, as a pooled prepared statement gets.
                connection.exec_driver_sql("SET plan_cache_mode = force_generic_plan")
            for number, (model, field, index) in enumerate(LOOKUPS):
                statement = store._entity_statement(
                    model,
                    {field: "wanted-value"},
                    engagement_id="project",
                    dialect=engine.dialect.name,
                )
                dialect = sqlite.dialect() if is_sqlite else postgresql.dialect()
                compiled = str(
                    statement.compile(
                        dialect=dialect, compile_kwargs={"literal_binds": True}
                    )
                )
                assert compiled.count("'wanted-value'") == 1
                if is_sqlite:
                    rows = connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + compiled.replace("'wanted-value'", "?"),
                        ("wanted-value",),
                    )
                    plan = " ".join(str(row[-1]) for row in rows)
                else:
                    connection.exec_driver_sql(
                        f"PREPARE lookup_{number}(text) AS "
                        + compiled.replace("'wanted-value'", "$1")
                    )
                    plan = "\n".join(
                        connection.exec_driver_sql(
                            f"EXPLAIN EXECUTE lookup_{number}('x')"
                        ).scalars()
                    )
                assert index in plan, (model.entity_kind, field, plan)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("kind", "key", "index"),
    [
        ("chat_subagents", "parent_session_id", "ix_entities_subagent_parent"),
        (
            "chat_subagent_messages",
            "parent_session_id",
            "ix_entities_subagent_message_parent",
        ),
        (
            "chat_agent_messages",
            "recipient_session_id",
            "ix_entities_agent_message_recipient",
        ),
        ("chat_goal_usage_charges", "goal_id", "ix_entities_goal_charge_goal"),
        ("chat_goals", "parent_goal_id", "ix_entities_goal_parent"),
    ],
)
async def test_a_chat_delete_finds_linked_records_by_index(
    store, location, kind, key, index
):
    stamp = utc_now()
    engine = create_engine(Database._normalize_sync_url(location))
    is_sqlite = engine.dialect.name == "sqlite"
    try:
        with engine.begin() as connection:
            connection.execute(
                insert(EntityRow),
                [
                    {
                        "id": f"row-{number}",
                        "kind": kind,
                        "engagement_id": "project",
                        "revision": 1,
                        "payload": {key: f"owner-{number % 200}"},
                        "created_at": stamp,
                        "updated_at": stamp,
                    }
                    for number in range(1000)
                ],
            )
        statement = select(EntityRow.id).where(
            payload_lookup(EntityRow, kind, key, ["owner-7", "owner-8"])
        )
        with engine.connect() as connection:
            connection.exec_driver_sql("ANALYZE entities")
            assert len(connection.scalars(statement).all()) == 10
            compiled = statement.compile(
                dialect=engine.dialect, compile_kwargs={"literal_binds": True}
            )
            plan = "\n".join(
                str(row[-1])
                for row in connection.exec_driver_sql(
                    ("EXPLAIN QUERY PLAN " if is_sqlite else "EXPLAIN ") + str(compiled)
                )
            )
        assert index in plan, plan
    finally:
        engine.dispose()


async def test_work_update_indexes_are_built_over_saved_updates(location):
    """Core's bootstrap builds them on a database that already holds rows."""
    engine = create_engine(Database._normalize_sync_url(location))
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "src/nebula/v3/migrations"),
    )
    update = WorkUpdate(
        id="saved",
        engagement_id="project",
        item_id="item",
        summary="synthetic",
        status="in_progress",
        actor_kind="agent",
        actor_id="agent",
    )
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0067_open_project_jobs")
        with engine.begin() as connection:
            connection.execute(
                insert(EntityRow).values(
                    id=update.id,
                    kind=update.entity_kind,
                    engagement_id=update.engagement_id,
                    revision=1,
                    payload=update.model_dump(mode="json"),
                    created_at=update.created_at,
                    updated_at=update.updated_at,
                )
            )
        store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
        try:
            await store.database.bootstrap()
            found = await store.find_entities(WorkUpdate, {"item_id": "item"})
            assert [item.id for item in found] == ["saved"]
        finally:
            await store.database.dispose()
        catalog = (
            "SELECT name FROM sqlite_master WHERE type = 'index'"
            if engine.dialect.name == "sqlite"
            else "SELECT c.relname FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indisvalid "
            "AND c.relnamespace = current_schema()::regnamespace"
        )
        with engine.connect() as connection:
            names = set(connection.exec_driver_sql(catalog).scalars())
        assert {
            "ix_entities_work_update_item",
            "ix_entities_work_update_source",
            "ix_entities_subagent_parent",
            "ix_entities_subagent_message_parent",
            "ix_entities_agent_message_recipient",
            "ix_entities_goal_charge_goal",
            "ix_entities_goal_parent",
        } <= names
    finally:
        engine.dispose()
