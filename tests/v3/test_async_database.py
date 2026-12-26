"""Task ownership, bounded acquisition, and cancellation of async Core storage."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import sqlite3
import subprocess
import sys

import aiosqlite
import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from nebula.v3.database import Database
from nebula.v3.database_pool import PoolSettings, connection_budget
from tests.v3.test_runtime_coordination import location as location


def test_connection_budget_charges_reserves_consumers_and_rollout_overlap():
    budget = connection_budget(
        PoolSettings(5, 12, 2), max_connections=100, postgres_reserved=3
    )
    assert budget.ceiling == budget.pool_size == 40
    assert budget.pool_size * budget.peak_processes + 3 + 5 + 12 <= 100


@pytest.mark.parametrize(
    "role,database,expected", [(30, -1, 6), (-1, 40, 11), (30, 40, 6)]
)
def test_connection_budget_honors_role_and_database_limits(role, database, expected):
    assert (
        connection_budget(
            PoolSettings(5, 12, 2),
            max_connections=100,
            postgres_reserved=3,
            role_limit=role,
            database_limit=database,
        ).ceiling
        == expected
    )


@pytest.mark.parametrize("size", [0, -1, 41])
def test_connection_budget_refuses_unbounded_or_oversized_pool(size):
    with pytest.raises(ValueError):
        connection_budget(
            PoolSettings(5, 12, 2, size), max_connections=100, postgres_reserved=3
        )


def test_connection_budget_refuses_no_remaining_capacity():
    with pytest.raises(ValueError):
        connection_budget(
            PoolSettings(5, 12, 2), max_connections=20, postgres_reserved=3
        )


def test_postgres_requires_explicit_deployment_budgets():
    with pytest.raises(ValueError, match="ADMIN_RESERVE"):
        PoolSettings.from_environment({})
    settings = PoolSettings.from_environment(
        {
            "NEBULA_V3_DB_ADMIN_RESERVE": "5",
            "NEBULA_V3_DB_OTHER_CONNECTIONS": "12",
            "NEBULA_V3_DB_PEAK_PROCESSES": "2",
        }
    )
    assert settings == PoolSettings(5, 12, 2)


@pytest.mark.parametrize("timeout", ["0", "-1", "inf", "nan"])
def test_pool_timeout_must_be_finite(timeout):
    with pytest.raises(ValueError):
        PoolSettings.from_environment({"NEBULA_V3_DB_POOL_TIMEOUT": timeout})


async def test_async_bootstrap_health_reopen_and_task_owned_sessions(tmp_path):
    async def exercise():
        db = Database(tmp_path / "async.db")
        try:
            await db.initialize()
            seen = []

            async def read():
                async with db.session() as session:
                    assert isinstance(session, AsyncSession)
                    seen.append(session)
                    return await session.scalar(text("SELECT 1"))

            assert await asyncio.gather(*(read() for _ in range(12))) == [1] * 12
            assert len({id(x) for x in seen}) == 12
            assert (await db.health())["journal_mode"] == "wal"
            assert db.pool_snapshot()["checked_out"] == 0
            assert db.pool_snapshot()["peak_checked_out"] <= 5
        finally:
            await db.dispose()
        reopened = Database(tmp_path / "async.db")
        try:
            assert (await reopened.health())["schema_version"] == 5
        finally:
            await reopened.dispose()

    (await exercise())


async def test_cancellation_rolls_back_and_releases_connection(tmp_path):
    async def exercise():
        db = Database(tmp_path / "cancel.db")
        entered = asyncio.Event()
        try:

            async def write():
                async with db.session() as session:
                    await session.execute(
                        text(
                            "INSERT INTO bootstrap_state (key,status,created_at) VALUES ('cancelled','pending',CURRENT_TIMESTAMP)"
                        )
                    )
                    entered.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(write())
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with db.session() as session:
                assert (
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM bootstrap_state WHERE key='cancelled'"
                        )
                    )
                    == 0
                )
            assert db.pool_snapshot()["checked_out"] == 0
        finally:
            await db.dispose()

    (await exercise())


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["commit", "rollback", "connection"])
async def test_cancellation_while_a_connection_returns_keeps_its_pool_slot(
    tmp_path, ending
):
    """Every stopped task used to be able to take one slot from the pool."""

    database = Database(tmp_path / "core.db")
    await database.initialize()
    running: list[asyncio.Task] = []

    async def work() -> None:
        if ending == "connection":
            async with database.connection() as connection:
                await connection.execute(text("SELECT 1"))
                await connection.commit()
                running.append(asyncio.current_task())
            return
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
            running.append(asyncio.current_task())
            if ending == "rollback":
                raise ValueError("refused")

    def returning(*_args) -> None:
        if running:
            running.pop().cancel()

    engine = database.engine.sync_engine
    event.listen(engine.pool, "reset", returning)
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(work())
        assert not running
        assert database.engine.sync_engine.pool.checkedout() == 0
    finally:
        await database.dispose()


@pytest.mark.anyio
async def test_cancellation_at_any_step_keeps_every_pool_slot(tmp_path):
    """The close that follows a cancelled reset must not meet the cancel too."""

    database = Database(tmp_path / "core.db")
    await database.initialize()

    async def work() -> None:
        async with database.session() as session:
            await session.execute(
                text("UPDATE bootstrap_state SET status = 'complete'")
            )

    try:
        for step in range(400):
            task = asyncio.create_task(work())
            if step % 2:
                await asyncio.sleep(step % 40 / 10_000)
            else:
                for _ in range(step % 40):
                    await asyncio.sleep(0)
            task.cancel()
            (ended,) = await asyncio.gather(task, return_exceptions=True)
            assert ended is None or isinstance(ended, asyncio.CancelledError)
        assert database.engine.sync_engine.pool.checkedout() == 0
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                while True:
                    await work()
        assert database.engine.sync_engine.pool.checkedout() == 0
    finally:
        await database.dispose()


@pytest.mark.anyio
async def test_a_cancelled_statement_releases_the_sqlite_write_lock(
    tmp_path, monkeypatch
):
    """SQLite keeps a closed connection's lock while a cursor is unfinished."""

    database = Database(tmp_path / "core.db")
    await database.initialize()
    running: list[asyncio.Task] = []

    async def work() -> None:
        async with database.session() as session:
            await session.execute(
                text("UPDATE bootstrap_state SET status = 'complete'")
            )
            running.append(asyncio.current_task())
            await session.execute(text("SELECT key FROM bootstrap_state"))

    execute = aiosqlite.Cursor.execute

    async def reading(cursor, sql, parameters=()):
        if running:
            # SQLite's thread runs the statement; its caller stops waiting.
            running.pop().cancel()
        return await execute(cursor, sql, parameters)

    monkeypatch.setattr(aiosqlite.Cursor, "execute", reading)
    try:
        # Held like a logged or not yet collected failure: it names the cursor.
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await asyncio.create_task(work())
        other = sqlite3.connect(tmp_path / "core.db", timeout=0.2, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()
        assert cancelled.value is not None
    finally:
        await database.dispose()


def test_a_connection_left_open_does_not_keep_the_process_alive(tmp_path):
    script = """
import asyncio, sys
from sqlalchemy import text
from nebula.v3.database import Database

async def main():
    global held
    held = Database(sys.argv[1]).engine.connect()
    await held.start()
    await held.execute(text("select 1"))

asyncio.run(main())
"""
    ended = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "left.db")], timeout=30
    )
    assert ended.returncode == 0


async def test_psycopg_socket_wait_raises_a_cancel_that_meets_readiness():
    # Importing nebula.v3.database installs the cancel-safe wait.
    import psycopg.waiting

    readable = asyncio.Event()
    waiter = asyncio.create_task(psycopg.waiting.wait_for(readable.wait(), 0.1))
    for _ in range(3):
        await asyncio.sleep(0)
    # The socket turns readable in the same loop pass as the cancel.
    readable.set()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter


async def test_pool_wait_raises_a_cancel_that_meets_a_returned_connection(tmp_path):
    db = Database(
        tmp_path / "pool-cancel.db", pool_settings=PoolSettings(1, 0, 1, timeout=5)
    )
    release = asyncio.Event()
    held = asyncio.Queue()

    async def hold():
        async with db.session() as session:
            await session.execute(text("SELECT 1"))
            held.put_nowait(True)
            await release.wait()

    holders = []
    try:
        await db.initialize()
        holders = [
            asyncio.create_task(hold())
            for _ in range(db.engine.sync_engine.pool.size())
        ]
        for _ in holders:
            await asyncio.wait_for(held.get(), 5)

        async def wait_for_connection():
            async with db.session() as session:
                await session.execute(text("SELECT 1"))

        waiter = asyncio.create_task(wait_for_connection())
        while db.pool_snapshot()["waiters"] == 0:
            await asyncio.sleep(0)
        for _ in range(5):
            await asyncio.sleep(0)
        loop = asyncio.get_running_loop()

        def cancel_with_the_returned_connection(*_):
            # Runs before the woken pool getter's task step, so the cancel and
            # the returned connection reach the waiter in the same loop pass.
            loop.call_soon(waiter.cancel)

        event.listen(
            db.engine.sync_engine,
            "checkin",
            cancel_with_the_returned_connection,
            once=True,
        )
        release.set()
        await asyncio.gather(*holders)
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert db.pool_snapshot()["checked_out"] == 0
    finally:
        release.set()
        await asyncio.gather(*holders)
        await db.dispose()


async def test_full_pool_waits_asynchronously_and_timeout_does_not_leak(tmp_path):
    async def exercise():
        db = Database(
            tmp_path / "pool.db", pool_settings=PoolSettings(1, 0, 1, timeout=0.05)
        )
        release = asyncio.Event()
        ready = asyncio.Queue()

        async def hold():
            async with db.session():
                ready.put_nowait(True)
                await release.wait()

        tasks = []
        try:
            await db.initialize()
            tasks = [asyncio.create_task(hold()) for _ in range(5)]
            for _ in tasks:
                await asyncio.wait_for(ready.get(), 5)
            ticks = 0

            async def heartbeat():
                nonlocal ticks
                for _ in range(8):
                    await asyncio.sleep(0.01)
                    ticks += 1

            async def blocked():
                with pytest.raises(PoolTimeoutError):
                    async with db.session():
                        pytest.fail("a sixth connection exceeded the bound")

            await asyncio.gather(heartbeat(), blocked())
            assert ticks == 8
            assert db.pool_snapshot()["timeouts"] == 1
            assert db.pool_snapshot()["peak_checked_out"] == 5
        finally:
            release.set()
            await asyncio.gather(*tasks)
            assert db.pool_snapshot()["checked_out"] == 0
            assert db.pool_snapshot()["waiters"] == 0
            await db.dispose()

    (await exercise())


async def test_one_connection_bulk_read_admission_is_shared_and_nestable():
    from nebula.v3.domain import Engagement
    from nebula.v3.read_workers import read_in_worker
    from nebula.v3.storage import NebulaStore

    async def exercise():
        database = Database(":memory:")
        store = NebulaStore(database)
        await database.initialize()
        try:
            async with database.bulk():
                async with database.bulk():
                    await store.create(Engagement(name="One connection"))
            async with store.transaction(immediate=True):
                assert len(await store.list_entities(Engagement)) == 1

            class Reader:
                def __init__(self):
                    self.store = store
                    self.active = 0
                    self.peak = 0

                async def read(self):
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                    try:
                        await asyncio.sleep(0.01)
                        return await self.store.list_entities(Engagement)
                    finally:
                        self.active -= 1

            reader = Reader()
            pages = await asyncio.gather(
                *(read_in_worker(reader.read) for _ in range(6))
            )
            assert all(len(page) == 1 for page in pages)
            assert reader.peak == 1
            assert database.pool_snapshot()["checked_out"] == 0
        finally:
            await store.event_history.close()
            await database.dispose()

    (await exercise())


pytestmark = pytest.mark.anyio


@pytest.mark.anyio
@pytest.mark.parametrize("location", ["postgresql"], indirect=True)
async def test_a_cancelled_commit_ends_when_postgresql_is_silent(location):
    """Stopping a task never waits for a server that no longer answers."""

    url = make_url(location)
    silent = asyncio.Event()
    pipes: list[asyncio.Task] = []

    async def forward(reader, writer) -> None:
        try:
            while data := await reader.read(65536):
                if silent.is_set():
                    await asyncio.Event().wait()
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    async def accept(reader, writer) -> None:
        upstream = await asyncio.open_connection(url.host, url.port or 5432)
        pipes.append(asyncio.create_task(forward(reader, upstream[1])))
        pipes.append(asyncio.create_task(forward(upstream[0], writer)))

    direct = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    async with direct.connection() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        # A password file names the server's own port, not the proxy's.
        password = driver.pgconn.password.decode() or None
    await direct.dispose()
    proxy = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = proxy.sockets[0].getsockname()[1]
    database = Database(
        url.set(host="127.0.0.1", port=port, password=password).render_as_string(
            hide_password=False
        ),
        pool_settings=PoolSettings(5, 12, 2, 5),
    )
    await database.initialize()

    async def work() -> None:
        async with database.session() as session:
            await session.execute(
                text("UPDATE bootstrap_state SET status = 'complete'")
            )
            silent.set()

    try:
        working = asyncio.create_task(work())
        await asyncio.wait_for(silent.wait(), 5)
        for _ in range(100):
            await asyncio.sleep(0.1)
            if working.done():
                break
            working.cancel()
        assert working.cancelled()
        assert database.engine.sync_engine.pool.checkedout() == 0
    finally:
        await asyncio.wait_for(database.dispose(), 10)
        for pipe in pipes:
            pipe.cancel()
        await asyncio.gather(*pipes, return_exceptions=True)
        proxy.close()
