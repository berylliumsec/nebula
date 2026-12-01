"""Dead-owner reconciliation reads live work through indexes, not history.

Reconciliation runs under the supervisor's operation lock, so a scan of a
large project's settled turns stalled every other project's recovery and the
deployment that waited on it.
"""

from datetime import timedelta

import pytest
from sqlalchemy import MetaData, Table, create_engine
from sqlalchemy.dialects import postgresql

from nebula.v3.database import Database, EntityRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import (
    ChatBackend,
    ChatTurn,
    ChatTurnStatus,
    HarnessTurn,
    HarnessTurnOrigin,
    utc_now,
)
from nebula.v3.runtime_orphan_recovery import (
    orphaned_turn_rows,
    unfinished_harness_turn_rows,
)
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

PROJECT = "project-large"


@pytest.fixture
def anyio_backend():
    return "asyncio"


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


async def test_reconcile_reads_open_turns_through_their_indexes(location):
    store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
    await store.database.bootstrap()
    engine = create_engine(
        Database._normalize_sync_url(location), pool_size=1, max_overflow=0
    )
    try:
        stamp = utc_now() - timedelta(days=1)
        turns, harness = [], []
        for index in range(1500):
            open_row = index % 300 == 0
            common = dict(
                engagement_id=PROJECT,
                session_id="chat",
                created_at=stamp + timedelta(seconds=index),
                updated_at=stamp + timedelta(seconds=index),
            )
            turns.append(
                ChatTurn(
                    **common,
                    id=f"turn-{index:05d}",
                    backend=ChatBackend.PROVIDER,
                    provider_profile_id="profile",
                    model="synthetic",
                    status=(
                        ChatTurnStatus.ROUTING if open_row else ChatTurnStatus.COMPLETE
                    ),
                )
            )
            harness.append(
                HarnessTurn(
                    id=f"harness-{index:05d}",
                    engagement_id=PROJECT,
                    harness_session_id="session",
                    origin=HarnessTurnOrigin.ANALYSIS,
                    prompt="prompt",
                    status="running" if open_row else "complete",
                    created_at=common["created_at"],
                    updated_at=common["updated_at"],
                )
            )
        for turn in turns:
            await store.create(turn)
        # Settled harness history written directly, as an older release left it.
        entities = Table("entities", MetaData(), autoload_with=engine)
        with engine.begin() as connection:
            connection.execute(
                entities.insert(),
                [
                    dict(
                        id=item.id,
                        kind=item.entity_kind,
                        engagement_id=item.engagement_id,
                        revision=1,
                        payload=item.model_dump(mode="json"),
                        created_at=item.created_at,
                        updated_at=item.updated_at,
                    )
                    for item in harness
                ],
            )
        # An open turn whose status projection was never written, as a
        # worker older than 0027 left it during a rolling deploy, is still
        # found by its payload.
        with engine.begin() as connection:
            connection.execute(
                entities.update()
                .where(entities.c.id == "turn-00300")
                .values(chat_turn_status=None)
            )
        dialect = engine.dialect.name
        open_ids = [f"{{}}-{index:05d}" for index in range(0, 1500, 300)]

        async with store.database.session() as session:
            found = list(await session.scalars(orphaned_turn_rows(PROJECT)))
            assert [row.id for row in found] == [
                item.format("turn") for item in open_ids
            ]
            found = list(
                await session.scalars(unfinished_harness_turn_rows(PROJECT, dialect))
            )
            assert [row.id for row in found] == [
                item.format("harness") for item in open_ids
            ]

        if dialect == "postgresql":
            # SQLite keeps no per-value statistics for these filters and
            # plans both through the kind and project index either way.
            assert "ix_entities_project_chat_turn_status" in _plan(
                engine, orphaned_turn_rows(PROJECT).with_only_columns(EntityRow.id)
            )
            assert "ix_entities_harness_turns_open" in _plan(
                engine,
                unfinished_harness_turn_rows(PROJECT, dialect).with_only_columns(
                    EntityRow.id
                ),
            )
    finally:
        engine.dispose()
        await store.event_history.close()
        await store.database.dispose()
