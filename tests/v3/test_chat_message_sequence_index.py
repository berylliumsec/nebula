"""PostgreSQL transcript head and tail reads seek through stored sequences."""

from datetime import timedelta
import re

import pytest
from sqlalchemy import create_engine, event, insert

from nebula.v3.database import Database, EntityRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import ChatMessage, utc_now
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import anyio_backend as anyio_backend
from tests.v3.test_open_claim_rows_index import _migrate
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


async def test_message_sequence_index_seeks_legacy_history(location):
    url = Database._normalize_sync_url(location)
    if not url.startswith("postgresql"):
        pytest.skip("PostgreSQL expression index and prepared query plans")
    engine = create_engine(url)
    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    store = NebulaStore(database)
    try:
        _migrate(engine, "0059_subagent_message_lookup")
        stamp = utc_now()

        def old_row(key, sequence, created_at, metadata, content="synthetic"):
            message = ChatMessage(
                id=key,
                engagement_id="project",
                session_id="target-chat",
                sequence=sequence,
                role="assistant",
                content=content,
                metadata=metadata,
                created_at=created_at,
                updated_at=created_at,
            )
            return dict(
                id=message.id,
                kind=message.entity_kind,
                engagement_id=message.engagement_id,
                chat_session_id=message.session_id,
                revision=message.revision,
                created_at=message.created_at,
                updated_at=message.updated_at,
                payload=message.model_dump(mode="json"),
            )

        rows = [old_row(f"history-{i}", i, stamp, {}) for i in range(1, 5001)]
        rows.extend(
            old_row(f"retracted-{i}", i, stamp, {"retracted_at": "legacy"})
            for i in range(5004, 5050)
        )
        rows.extend(
            [
                old_row(
                    "nul-content",
                    5002,
                    stamp - timedelta(days=1),
                    {},
                    "before\x00after",
                ),
                old_row("tie-a", 5003, stamp, {"retracted_at": []}),
                old_row("tie-b", 5003, stamp, {"retracted_at": 0}),
            ]
        )
        with engine.begin() as connection:
            connection.execute(insert(EntityRow), rows)
        # This upgrades a populated schema through Core's normal bootstrap.
        await database.initialize()
        with engine.begin() as connection:
            connection.exec_driver_sql("ANALYZE entities")

        queries = []

        def observe(_connection, _cursor, sql, parameters, _context, _many):
            if "nebula_chat_message_sequence(" in sql:
                queries.append((sql, parameters))

        event.listen(database.engine.sync_engine, "before_cursor_execute", observe)
        assert await store.max_chat_message_sequence("target-chat") == 5049
        recent = await store.recent_chat_messages("target-chat", limit=3)
        assert [(item.id, item.content) for item in recent] == [
            ("nul-content", "before\x00after"),
            ("tie-a", "synthetic"),
            ("tie-b", "synthetic"),
        ]
        assert len(queries) >= 4
        assert all("LIMIT" in sql for sql, _ in queries[1:])

        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
            for pos, (statement, parameters) in enumerate(queries[:2]):
                # First page has only the session ID and page size parameters.
                slots = {key: index for index, key in enumerate(parameters, 1)}
                prepared = re.sub(
                    r"%\((\w+)\)s", lambda found: f"${slots[found[1]]}", statement
                )
                connection.exec_driver_sql(f"PREPARE sequence_test_{pos} AS {prepared}")
                bound = ", ".join(
                    "'target-chat'" if value == "target-chat" else str(int(value))
                    for value in parameters.values()
                )
                plan = "\n".join(
                    connection.exec_driver_sql(
                        f"EXPLAIN (COSTS OFF) EXECUTE sequence_test_{pos} ({bound})"
                    ).scalars()
                )
                assert "ix_entities_chat_message_sequence" in plan
                assert "Sort" not in plan
                assert "Limit" in plan
    finally:
        await store.event_history.close()
        await database.dispose()
        engine.dispose()
