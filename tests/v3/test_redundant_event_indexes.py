"""Index maintenance and compatibility on populated Core databases."""

from datetime import timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, insert, select, text
from sqlalchemy.exc import IntegrityError

from nebula.v3.database import Database, EntityRow, RunEventRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import Artifact, ToolCall, utc_now
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import location as location

PREVIOUS = "0063_context_snapshot_latest"
REPLAY_INDEXES = {
    "run_events": "ix_run_events_replay",
    "operation_events": "ix_operation_events_replay",
    "chat_turn_step_events": "ix_chat_turn_steps_replay",
    "chat_turn_checkpoints": "ix_chat_turn_checkpoints_latest",
}


def _migrate(engine, action):
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "src/nebula/v3/migrations"),
    )
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        action(config, PREVIOUS)


def _index_names(engine, table):
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            return set(
                connection.execute(
                    text(
                        "SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = :table"
                    ),
                    {"table": table},
                ).scalars()
            )
    return {index["name"] for index in inspect(engine).get_indexes(table)}


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_upgrade_preserves_event_replay_and_linked_artifact_seek(
    location, anyio_backend
):
    engine = create_engine(Database._normalize_sync_url(location))
    store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
    try:
        _migrate(engine, command.upgrade)
        timestamp = utc_now()
        records = [
            Artifact(
                id=f"artifact-{index}",
                engagement_id="project",
                sha256="0" * 64,
                size=1,
                storage_path=f"synthetic/{index}",
                metadata={"tool_call_id": "call"} if index in {1000, 1001} else {},
                created_at=timestamp + timedelta(seconds=index),
                updated_at=timestamp + timedelta(seconds=index),
            )
            for index in range(2000)
        ]
        tool_call = ToolCall(
            id="harness-call",
            engagement_id="project",
            run_id="run",
            origin="mission",
            tool_name="synthetic.noop",
            status="running",
            risk_class="local_read",
            metadata={"harness_turn_id": "turn"},
        )
        with engine.begin() as connection:
            connection.execute(
                insert(EntityRow).values(
                    id=tool_call.id,
                    kind="tool_calls",
                    engagement_id=tool_call.engagement_id,
                    tool_call_harness_turn_id="turn",
                    tool_call_status=tool_call.status.value,
                    revision=tool_call.revision,
                    payload=tool_call.model_dump(mode="json"),
                    created_at=tool_call.created_at,
                    updated_at=tool_call.updated_at,
                )
            )
            connection.execute(
                insert(EntityRow),
                [
                    dict(
                        id=item.id,
                        kind="artifacts",
                        engagement_id=item.engagement_id,
                        artifact_tool_call_id=item.metadata.get("tool_call_id"),
                        revision=item.revision,
                        payload=item.model_dump(mode="json"),
                        created_at=item.created_at,
                        updated_at=item.updated_at,
                    )
                    for item in records
                ],
            )
            connection.execute(
                insert(RunEventRow),
                [
                    dict(
                        id=f"event-{sequence}",
                        run_id="run",
                        sequence=sequence,
                        event_type="fixture",
                    )
                    for sequence in (1, 2, 3)
                ],
            )

        if engine.dialect.name == "postgresql":
            with engine.connect() as connection:
                original_artifact_index_bytes = connection.exec_driver_sql(
                    "SELECT pg_relation_size('ix_entities_artifact_tool_call_created')"
                ).scalar_one()

        # Exercise the same populated migration path used at Core startup.
        await store.database.initialize()
        for table, index in REPLAY_INDEXES.items():
            assert index not in _index_names(engine, table)

        assert [
            item.id for item in await store.list_tool_call_artifacts("project", "call")
        ] == ["artifact-1000", "artifact-1001"]
        assert [
            item.id
            for item in await store.list_harness_turn_tool_calls(
                "turn", engagement_id="project", statuses=["running", "approved"]
            )
        ] == ["harness-call"]
        replay = (
            select(RunEventRow.sequence)
            .where(RunEventRow.run_id == "run", RunEventRow.sequence > 1)
            .order_by(RunEventRow.sequence)
        )
        assert [
            event.sequence
            for event in await store.replay_events("run", after_sequence=1)
        ] == [2, 3]
        with engine.begin() as connection:
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    insert(RunEventRow).values(
                        id="duplicate", run_id="run", sequence=2, event_type="fixture"
                    )
                )
            if engine.dialect.name == "postgresql":
                connection.exec_driver_sql("ANALYZE entities")
                connection.exec_driver_sql(
                    "SET LOCAL plan_cache_mode = force_generic_plan"
                )
                connection.exec_driver_sql(
                    "PREPARE lookup_artifacts (varchar, varchar, varchar) AS "
                    "SELECT * FROM entities WHERE kind=$1 AND engagement_id=$2 "
                    "AND artifact_tool_call_id=$3 ORDER BY created_at, id"
                )
                plan = "\n".join(
                    connection.exec_driver_sql(
                        "EXPLAIN EXECUTE lookup_artifacts('artifacts', 'project', 'call')"
                    ).scalars()
                )
                connection.exec_driver_sql("DEALLOCATE lookup_artifacts")
                assert "ix_entities_linked_artifact_created" in plan
                assert "Sort" not in plan
                linked_artifact_index_bytes = connection.exec_driver_sql(
                    "SELECT pg_relation_size('ix_entities_linked_artifact_created')"
                ).scalar_one()
                assert linked_artifact_index_bytes < original_artifact_index_bytes
                connection.exec_driver_sql(
                    "PREPARE lookup_harness_call (varchar, varchar, varchar, varchar, varchar) AS "
                    "SELECT * FROM entities WHERE kind=$1 AND tool_call_harness_turn_id=$2 "
                    "AND engagement_id=$3 AND tool_call_status IN ($4, $5)"
                )
                plan = "\n".join(
                    connection.exec_driver_sql(
                        "EXPLAIN EXECUTE lookup_harness_call"
                        "('tool_calls', 'turn', 'project', 'running', 'approved')"
                    ).scalars()
                )
                connection.exec_driver_sql("DEALLOCATE lookup_harness_call")
                assert "ix_entities_linked_harness_call_created" in plan
                assert {
                    "ix_entities_artifact_tool_call_created",
                    "ix_entities_tool_call_turn_status_created",
                }.isdisjoint(_index_names(engine, "entities"))

        await store.database.dispose()
        _migrate(engine, command.downgrade)
        for table, index in REPLAY_INDEXES.items():
            assert index in _index_names(engine, table)
        assert {
            "ix_entities_artifact_tool_call_created",
            "ix_entities_tool_call_turn_status_created",
        } <= _index_names(engine, "entities")
        with engine.connect() as connection:
            assert connection.scalars(replay).all() == [2, 3]
    finally:
        await store.event_history.close()
        await store.database.dispose()
        engine.dispose()
