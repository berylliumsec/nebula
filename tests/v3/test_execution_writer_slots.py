"""Writers queued on a runtime's key leave pool connections for its readers.

An execution worker's writers all wait for one per-runtime advisory key, so
only one makes progress at a time. Each waiting writer used to hold a pooled
connection, and a busy project's writer queue filled the whole pool: read-only
transactions, which never take that key, then waited for a connection behind
every queued writer.
"""

import asyncio

import pytest

from nebula.v3.database import Database, writer_slot_count
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import Engagement
from nebula.v3.execution_scope import execution_context
from tests.v3.test_execution_locks import SETTLE, _held, _rename
from tests.v3.test_execution_locks import fleet as fleet
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_writers_may_hold_at_most_half_the_pool():
    assert writer_slot_count(3) is None
    assert writer_slot_count(4) == 2
    assert writer_slot_count(5) == 2
    assert writer_slot_count(8) == 4


async def test_a_read_gets_a_connection_while_writers_queue_on_the_runtime_key(
    fleet,
):
    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    database = alpha.database
    async with _held(alpha, leases["alpha"], _rename("alpha", "held")):
        assert database.writer_slots is not None
        # More queued writers than the pool has connections.
        writers = [
            asyncio.create_task(_write(alpha, leases["alpha"], f"queued-{index}"))
            for index in range(database.pool_size + 2)
        ]
        try:
            await _until(lambda: database.writer_slots.locked())
            # The writers hold only their slots' connections; the rest of
            # the pool still serves a read-only read at once.
            assert database.pool_state["checked_out"] <= database.writer_slot_limit
            with execution_context(leases["alpha"]), database.read_only():
                async with asyncio.timeout(SETTLE):
                    read = await alpha.get(Engagement, "alpha")
            assert read.description != "held"
            assert not any(task.done() for task in writers)
        except BaseException:
            for task in writers:
                task.cancel()
            raise
    # Released, every queued writer still commits, one at a time.
    async with asyncio.timeout(SETTLE * 3):
        await asyncio.gather(*writers)
    assert (await control.get(Engagement, "alpha")).description.startswith("queued-")
    assert not database.writer_slots.locked()


async def test_a_ledger_connection_returns_its_slot_when_closed(fleet):
    _, _, runtimes, leases = fleet
    database = runtimes["alpha"].database
    await database.initialize()
    limit = database.writer_slot_limit
    assert limit is not None
    with execution_context(leases["alpha"]):
        held = [await database.connect() for _ in range(limit)]
        waiting = asyncio.create_task(database.connect())
        try:
            await asyncio.sleep(0.2)
            assert not waiting.done()
            await held.pop().close()
            async with asyncio.timeout(SETTLE):
                held.append(await waiting)
        finally:
            for connection in held:
                await connection.close()
        # Every slot came back, including after repeated use.
        for _ in range(limit * 3):
            connection = await database.connect()
            await connection.close()
    assert database.writer_slots._value == limit


async def test_a_failed_writer_session_returns_its_slot(fleet):
    _, _, runtimes, leases = fleet
    database = runtimes["alpha"].database
    await database.initialize()
    limit = database.writer_slot_limit
    with execution_context(leases["alpha"]):
        for _ in range(limit * 2):
            with pytest.raises(RuntimeError):
                async with database.session():
                    raise RuntimeError("abandoned")
    assert database.writer_slots._value == limit


async def test_processes_outside_execution_workers_have_no_writer_cap(location):
    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    try:
        await database.initialize()
        assert database.writer_slots is None
        async with database.session():
            pass
    finally:
        await database.dispose()


async def _write(store, lease, name):
    with execution_context(lease):
        await store.update(Engagement, "alpha", {"description": name})


async def _until(predicate):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE
    while not predicate():
        assert loop.time() < deadline, "writers never filled their slots"
        await asyncio.sleep(0.02)
