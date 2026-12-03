"""The current snapshot lookup also handles envelopes saved by older Core."""

from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from nebula.v3.context import ContextCompactor
from nebula.v3.database import Database, EntityRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import ContextOwnerType, ContextSnapshot, ContextSnapshotStatus
from nebula.v3.storage import NebulaStore
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_latest_context_snapshot_indexes_legacy_payloads(location):
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "src/nebula/v3/migrations"),
    )
    previous = (
        ScriptDirectory.from_config(config)
        .get_revision("0063_context_snapshot_latest")
        .down_revision
    )
    engine = create_engine(Database._normalize_sync_url(location))
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    legacy = ContextSnapshot(
        id="snapshot-legacy",
        engagement_id="project",
        owner_type=ContextOwnerType.CHAT_SESSION,
        owner_id="chat",
        status=ContextSnapshotStatus.FAILED,
        error="Existing permitted text with NUL: \x00",
        model="synthetic",
        provider_profile_id="synthetic",
        prompt_version="test",
        source_sha256="a" * 64,
        created_at=stamp,
        updated_at=stamp,
    )
    payload = legacy.model_dump(mode="json")
    del payload["version"]
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, previous)
        connection.execute(
            EntityRow.__table__.insert().values(
                id=legacy.id,
                kind=legacy.entity_kind,
                engagement_id=legacy.engagement_id,
                revision=legacy.revision,
                payload=payload,
                created_at=stamp,
                updated_at=stamp,
            )
        )
        connection.commit()
    engine.dispose()
    store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
    try:
        latest = await ContextCompactor(store).latest(
            ContextOwnerType.CHAT_SESSION, legacy.owner_id, legacy.engagement_id
        )
        assert latest == legacy
    finally:
        await store.event_history.close()
        await store.database.dispose()
