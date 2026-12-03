"""Exercise the recovery projection across migration and retained event writers."""

from importlib import import_module
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, delete, event, insert

from nebula.v3.database import Database, OperationEventRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import OperationEvent
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import (
    anyio_backend as anyio_backend,
    location as location,
)

MIGRATION = import_module("nebula.v3.migrations.versions.0065_open_container_terminals")


def _event(operation_id, sequence, event_type, kind="container_terminal"):
    return OperationEvent(
        operation_id=operation_id,
        operation_kind=kind,
        engagement_id="synthetic-project",
        sequence=sequence,
        event_type=event_type,
        payload={"text": "synthetic"},
    ).model_dump()


@pytest.mark.anyio
async def test_terminal_recovery_projection_handles_existing_and_legacy_writes(
    location,
):
    engine = create_engine(Database._normalize_sync_url(location))
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "src/nebula/v3/migrations"),
    )
    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    store = NebulaStore(database)
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0059_subagent_message_lookup")
        with engine.begin() as connection:
            connection.execute(
                insert(OperationEventRow),
                [
                    _event("unrelated", sequence, "harness.delta", "harness_turn")
                    for sequence in range(1, 3001)
                ]
                + [
                    _event("open", 1, "container_terminal.pending"),
                    _event("open", 2, "container_terminal.running"),
                    _event("ended", 1, "container_terminal.pending"),
                    _event("ended", 2, "container_terminal.terminal"),
                    _event("ended", 3, "container_terminal.command"),
                    _event("mixed-kind", 1, "container_terminal.pending"),
                    _event("mixed-kind", 2, "container_terminal.terminal", "legacy"),
                    _event("mixed-kind", 3, "container_terminal.command"),
                ],
            )
            connection.exec_driver_sql("ANALYZE operation_events")
        await database.initialize()

        # Direct event writes model the retained version, which knows only the ledger.
        with engine.begin() as connection:
            connection.execute(
                insert(OperationEventRow),
                [
                    _event("open", 3, "container_terminal.command"),
                    _event("ended", 4, "container_terminal.command"),
                    _event("live-writer", 1, "container_terminal.running"),
                    _event("live-writer", 2, "container_terminal.terminal"),
                    _event("live-writer", 3, "container_terminal.command"),
                ],
            )
            connection.exec_driver_sql("ANALYZE")

        queries = []

        def capture(_connection, _cursor, sql, parameters, _context, _executemany):
            if sql.startswith("SELECT") and "open_container_terminals" in sql:
                queries.append((sql, parameters))

        event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
        try:
            recovered = await store.open_container_terminal_events()
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
        assert [(item.operation_id, item.sequence) for item in recovered] == [
            ("open", 3)
        ]
        [(sql, parameters)] = queries
        with engine.begin() as connection:
            if engine.dialect.name == "postgresql":
                backfill_plan = "\n".join(
                    connection.exec_driver_sql(
                        "EXPLAIN " + MIGRATION.BACKFILL_SELECT
                    ).scalars()
                )
                assert MIGRATION.INDEX in backfill_plan
                assert "Seq Scan on operation_events" not in backfill_plan
                plan = "\n".join(
                    connection.exec_driver_sql("EXPLAIN " + sql, parameters).scalars()
                )
                assert "Seq Scan on operation_events" not in plan
                assert "operation_events_pkey" in plan
            else:
                plan = "\n".join(
                    str(row[-1])
                    for row in connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + sql, parameters
                    )
                )
                assert "SCAN operation_events" not in plan
                assert "SEARCH operation_events" in plan

        # Retention may remove orphaned projects' immutable events. The open
        # projection disappears with its referenced event in the same transaction.
        async with database.session() as session:
            await session.execute(
                delete(OperationEventRow).where(
                    OperationEventRow.operation_id == "open"
                )
            )
        assert await store.open_container_terminal_events() == []
    finally:
        await store.event_history.close()
        await database.dispose()
        engine.dispose()
