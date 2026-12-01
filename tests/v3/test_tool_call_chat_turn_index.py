"""Recovery finds one chat turn's tool calls through an index, not a scan."""

from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, select, text
from sqlalchemy.dialects import postgresql

from nebula.v3.database import Database, EntityRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import RiskClass, ToolCall, utc_now
from nebula.v3.query_predicates import tool_call_chat_turn
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

INDEX = "ix_entities_tool_call_chat_turn"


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


def _save_history(engine):
    """Tool calls written by the previous release, before the index existed."""

    entities = Table("entities", MetaData(), autoload_with=engine)
    stamp = utc_now() - timedelta(days=1)
    rows = []
    for index in range(3000):
        call = ToolCall(
            id=f"call-{index:05d}",
            engagement_id=f"project-{index % 3}",
            chat_turn_id=f"turn-{index // 3}",
            run_id="run",
            tool_name="inert.read",
            risk_class=RiskClass.LOCAL_READ,
            created_at=stamp + timedelta(seconds=index),
            updated_at=stamp + timedelta(seconds=index),
        )
        rows.append(
            dict(
                id=call.id,
                kind=call.entity_kind,
                engagement_id=call.engagement_id,
                revision=1,
                payload=call.model_dump(mode="json"),
                created_at=call.created_at,
                updated_at=call.updated_at,
            )
        )
    with engine.begin() as connection:
        connection.execute(entities.insert(), rows)


async def test_turn_tool_calls_saved_before_the_index_are_found_through_it(location):
    engine = create_engine(
        Database._normalize_sync_url(location), pool_size=1, max_overflow=0
    )
    try:
        _migrate(engine, "0055_deployment_receipt_action")
        _save_history(engine)
        # Core's own bootstrap migrates inside its transaction.
        store = NebulaStore(
            Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
        )
        await store.database.bootstrap()
        try:
            calls = await store.find_entities(ToolCall, {"chat_turn_id": "turn-7"})
            assert sorted(call.id for call in calls) == [
                "call-00021",
                "call-00022",
                "call-00023",
            ]
        finally:
            await store.database.dispose()
        statement = select(EntityRow.id).where(tool_call_chat_turn(EntityRow, "x"))
        if engine.dialect.name != "postgresql":
            compiled = str(
                statement.compile(engine, compile_kwargs={"literal_binds": True})
            )
            with engine.connect() as connection:
                connection.exec_driver_sql("ANALYZE")
                plan = " ".join(
                    str(row[-1])
                    for row in connection.exec_driver_sql(
                        f"EXPLAIN QUERY PLAN {compiled.replace(chr(39) + 'x' + chr(39), '?')}",
                        ("turn-7",),
                    )
                )
            assert INDEX in plan
            return
        compiled = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).replace("'x'", "$1")
        with engine.connect() as connection:
            assert connection.scalar(
                text("SELECT indisvalid FROM pg_index WHERE indexrelid = CAST(:name AS regclass)"),
                {"name": INDEX},
            )
            connection.exec_driver_sql("ANALYZE entities")
            # A prepared statement's generic plan, as a pooled driver reuses it.
            connection.exec_driver_sql("SET plan_cache_mode = force_generic_plan")
            connection.exec_driver_sql(f"PREPARE turn_calls(text) AS {compiled}")
            plan = "\n".join(
                connection.exec_driver_sql(
                    "EXPLAIN EXECUTE turn_calls('turn-7')"
                ).scalars()
            )
        assert INDEX in plan
    finally:
        engine.dispose()
