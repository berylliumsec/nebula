"""A worker's own command claim and finish do not wait for its open transactions."""

import asyncio

import pytest
from sqlalchemy import text

from tests.v3.test_runtime_coordination import (
    cluster as cluster,
    location as location,
    submit,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_command_claim_and_finish_overlap_the_owners_transactions(cluster):
    (first, _), stores, _ = cluster
    if stores[0].database.engine.dialect.name != "postgresql":
        pytest.skip("row lock modes are PostgreSQL's")
    lease = await first.claim_project("project", "old")
    receipt = await submit(first)
    # An execution transaction of the owner, still open: it holds the
    # ownership row FOR KEY SHARE until it commits.
    async with stores[0].database.session() as execution:
        await execution.execute(
            text(
                "SELECT project_id FROM project_ownership "
                "WHERE project_id = 'project' FOR KEY SHARE"
            )
        )
        claimed = await asyncio.wait_for(first.claim_next(lease), 5)
        assert claimed is not None
        assert claimed.receipt.command_id == receipt.command_id
        await asyncio.wait_for(
            first.finish_command(lease, receipt.command_id, result={"ok": True}), 5
        )
        # Handoff, quiesce and retirement steps still wait for it.
        waiting = asyncio.create_task(_fenced_default(first, lease))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await execution.rollback()
    await asyncio.wait_for(waiting, 5)


async def _fenced_default(coordinator, lease):
    async with coordinator.fenced(lease):
        pass
