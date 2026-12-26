"""Open claims are read through their partial indexes, not settled history."""

from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine
from sqlalchemy.dialects import postgresql

from nebula.v3.database import Database, EntityRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import (
    AgentRun,
    ChatGoal,
    ChatSubagent,
    EngagementExport,
    HarnessSession,
    HarnessTurn,
    HarnessTurnOrigin,
    KnowledgeSource,
    utc_now,
)
from nebula.v3.query_predicates import OPEN_CLAIM_ROWS
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

SETTLED = {
    "chat_goals": "cancelled",
    "harness_turns": "complete",
    "harness_sessions": "idle",
    "chat_subagents": "completed",
    "runs": "complete",
    "knowledge": "ready",
    "engagement_exports": "ready",
}
MODELS = {
    "chat_goals": ChatGoal,
    "harness_turns": HarnessTurn,
    "harness_sessions": HarnessSession,
    "chat_subagents": ChatSubagent,
    "runs": AgentRun,
    "knowledge": KnowledgeSource,
    "engagement_exports": EngagementExport,
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _migrate(engine, revision):
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "src/nebula/v3/migrations"),
    )
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def _record(kind, index, status, stamp):
    common = dict(
        id=f"{kind}-{index:05d}",
        engagement_id=f"project-{index % 3}",
        created_at=stamp,
        updated_at=stamp,
    )
    if kind == "chat_goals":
        return ChatGoal(
            **common,
            session_id="chat",
            objective="goal",
            completion_criteria=["done"],
            status=status,
        )
    if kind == "harness_turns":
        return HarnessTurn(
            **common,
            harness_session_id="session",
            origin=HarnessTurnOrigin.ANALYSIS,
            prompt="prompt",
            status=status,
        )
    if kind == "harness_sessions":
        return HarnessSession(
            **common, harness_profile_id="profile", model="model", status=status
        )
    if kind == "chat_subagents":
        return ChatSubagent(
            **common,
            parent_session_id="parent",
            parent_turn_id="parent-turn",
            child_session_id=f"child-{index}",
            name="child",
            task="task",
            status=status,
            finished_at=None if status == "running" else stamp,
        )
    if kind == "knowledge":
        return KnowledgeSource(
            **common, name="note.txt", source_type="document", status=status
        )
    if kind == "engagement_exports":
        return EngagementExport(**common, status=status)
    return AgentRun(**common, objective="run", status=status)


def _save_history(engine):
    """Records written by the previous release, before the indexes existed."""

    entities = Table("entities", MetaData(), autoload_with=engine)
    stamp = utc_now() - timedelta(days=1)
    rows = []
    for kind, open_values in OPEN_CLAIM_ROWS.items():
        for index in range(1200):
            # Every 200th row is still open, cycling through the open states.
            status = (
                open_values[(index // 200) % len(open_values)]
                if index % 200 == 0
                else SETTLED[kind]
            )
            entity = _record(kind, index, status, stamp + timedelta(seconds=index))
            rows.append(
                dict(
                    id=entity.id,
                    kind=entity.entity_kind,
                    engagement_id=entity.engagement_id,
                    revision=1,
                    payload=entity.model_dump(mode="json"),
                    created_at=entity.created_at,
                    updated_at=entity.updated_at,
                )
            )
    with engine.begin() as connection:
        connection.execute(entities.insert(), rows)


def _plan(engine, statement):
    if engine.dialect.name == "postgresql":
        compiled = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        with engine.connect() as connection:
            connection.exec_driver_sql("ANALYZE entities")
            return "\n".join(
                connection.exec_driver_sql("EXPLAIN " + compiled).scalars()
            )
    compiled = str(statement.compile(engine, compile_kwargs={"literal_binds": True}))
    with engine.connect() as connection:
        connection.exec_driver_sql("ANALYZE")
        return " ".join(
            str(row[-1])
            for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + compiled)
        )


async def test_open_claims_saved_before_the_indexes_are_read_through_them(location):
    engine = create_engine(
        Database._normalize_sync_url(location), pool_size=1, max_overflow=0
    )
    try:
        _migrate(engine, "0056_tool_call_chat_turn_lookup")
        _save_history(engine)
        # Core's own bootstrap migrates inside its transaction.
        store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
        await store.database.bootstrap()
        try:
            dialect = store.database.engine.dialect.name
            for kind, open_values in OPEN_CLAIM_ROWS.items():
                model = MODELS[kind]
                found = await store.find_entities(model, {"status": list(open_values)})
                assert [item.id for item in found] == [
                    f"{kind}-{index:05d}" for index in range(0, 1200, 200)
                ]
                # One open state alone, scoped to a project, as recovery and
                # the auditor read it.
                one = await store.find_entities(
                    model, {"status": open_values[0]}, engagement_id="project-0"
                )
                assert {
                    str(getattr(item.status, "value", item.status)) for item in one
                } == {open_values[0]}
                statement = store._entity_statement(
                    model, {"status": open_values[-1]}, dialect=dialect
                )
                assert statement is not None
                assert f"ix_entities_{kind}_open" in _plan(
                    engine, statement.with_only_columns(EntityRow.id)
                )
            # A settled status is not an open claim: no implied predicate.
            settled = store._entity_statement(
                ChatGoal, {"status": "cancelled"}, dialect=dialect
            )
            assert settled is not None and "ix_entities_chat_goals_open" not in _plan(
                engine, settled
            )
        finally:
            await store.event_history.close()
            await store.database.dispose()
    finally:
        engine.dispose()


async def test_an_invalid_job_index_is_replaced_and_a_second_start_is_harmless(
    location,
):
    engine = create_engine(
        Database._normalize_sync_url(location), pool_size=1, max_overflow=0
    )
    try:
        _migrate(engine, "0065_open_container_terminals")
        _save_history(engine)
        postgres = engine.dialect.name == "postgresql"
        if postgres:
            # What an interrupted concurrent build leaves behind.
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE INDEX ix_entities_knowledge_open ON entities (id)"
                )
                connection.exec_driver_sql(
                    "UPDATE pg_index SET indisvalid = false WHERE indexrelid = "
                    "'ix_entities_knowledge_open'::regclass"
                )
        for _start in range(2):
            store = NebulaStore(
                Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
            )
            await store.database.bootstrap()
            await store.event_history.close()
            await store.database.dispose()
        with engine.connect() as connection:
            if postgres:
                rows = connection.exec_driver_sql(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname = "
                    "current_schema() AND indexname = 'ix_entities_knowledge_open'"
                )
                (definition,) = rows.scalars()
                assert "(kind, created_at, id)" in definition
                assert connection.exec_driver_sql(
                    "SELECT indisvalid FROM pg_index WHERE indexrelid = "
                    "'ix_entities_knowledge_open'::regclass"
                ).scalar()
    finally:
        engine.dispose()
