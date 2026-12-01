"""An execution transaction's fence costs one round trip at each end, after its locks."""

import psycopg
import pytest

from nebula.v3.domain import Engagement
from nebula.v3.execution_scope import execution_context
from tests.v3.test_execution_scope import execution as execution
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

FENCE_MARKERS = (
    "pg_advisory_xact_lock",
    "set_config(",
    "project_ownership",
    "runtime_instances",
    "clock_timestamp",
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_each_fence_takes_one_round_trip_after_its_locks(execution, monkeypatch):
    control, runtime, _, lease = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("the folded fence statements are PostgreSQL's")
    fences: list[str] = []
    execute = psycopg.AsyncCursor.execute

    async def counted(self, query, *args, **kwargs):
        text = query if isinstance(query, str) else str(query)
        if any(marker in text for marker in FENCE_MARKERS):
            fences.append(text)
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.AsyncCursor, "execute", counted)
    with execution_context(lease):
        await runtime.update(Engagement, "mine", {"name": "renamed"}, expected_revision=1)
    monkeypatch.undo()
    assert (await control.get(Engagement, "mine")).name == "renamed"
    # Each transaction begins with two: the locks, then the owner rows, clock
    # and process lease. The one write transaction commits with one more: the
    # clock, the process lease and the owner rows.
    begins = sum(text.startswith("WITH execution AS") for text in fences)
    assert begins >= 1
    assert len(fences) == 2 * begins + 1, "\n".join(f[:160] for f in fences)
