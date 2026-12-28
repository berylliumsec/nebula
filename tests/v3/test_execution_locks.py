"""PostgreSQL lock contracts between execution workers of different projects.

Each runtime's transactions run one at a time and every runtime is fenced by
its ownership rows, while runtimes that own different projects run side by
side. Rows shared by all projects, and host Work batches, still serialize with
every execution transaction.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import OperationalError

from nebula.v3.database import Database, EntityRow, ProjectHandoffRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import (
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    OperationEvent,
    ProviderProfile,
    utc_now,
)
from nebula.v3.event_history import purge_event_history
from nebula.v3.execution_scope import ReadOnlyExecutionWrite, execution_context
from nebula.v3.provider_scheduler import ProviderScheduler
from nebula.v3.runtime_coordination import (
    CoordinationConflict,
    LeaseLost,
    RuntimeCoordination,
)
from nebula.v3.runtime_work_batches import RuntimeWorkBatches
from nebula.v3.storage import NebulaStore, NotFoundError
from tests.v3.test_deployment_lifecycle import host as host
from tests.v3.test_deployment_lifecycle import worker
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

SETTLE = 10.0


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _pool():
    return PoolSettings(5, 12, 2, 5)


def _postgres_only(location):
    if not isinstance(location, str):
        pytest.skip("SQLite admits one writer with BEGIN IMMEDIATE; no advisory keys")


def _execution_store(location, runtime_id):
    return NebulaStore(
        Database(
            location,
            bootstrap=False,
            execution_runtime_id=runtime_id,
            pool_settings=_pool(),
        )
    )


async def _close(*stores):
    for store in stores:
        await store.event_history.close()
        await store.database.dispose()


@pytest.fixture
async def fleet(location):
    """Two projects, each owned by its own execution runtime, plus shared rows."""
    _postgres_only(location)
    control = NebulaStore(Database(location, pool_settings=_pool()))
    runtimes = {}
    try:
        for project in ("alpha", "beta"):
            await control.create(Engagement(id=project, name=project))
        for shared in ("shared-a", "shared-b"):
            await control.create(
                ProviderProfile(id=shared, name=shared, provider_type="openrouter")
            )
        coordinator = RuntimeCoordination(control.database)
        leases = {}
        for project in ("alpha", "beta"):
            runtime_id = "runtime-" + project
            await coordinator.register_runtime(runtime_id, "fixture")
            leases[project] = await coordinator.claim_project(project, runtime_id)
            runtimes[project] = _execution_store(location, runtime_id)
        yield control, coordinator, runtimes, leases
    finally:
        await _close(*runtimes.values(), control)


async def _pid(session):
    return await session.scalar(text("SELECT pg_backend_pid()"))


async def _blocked(control, holder, locktype):
    """Lock waits of ``locktype`` that backend ``holder`` is blocking."""
    async with control.database.session() as session:
        return await session.scalar(
            text(
                "SELECT count(*) FROM pg_locks WHERE NOT granted "
                "AND locktype = :kind AND CAST(:holder AS integer) = "
                "ANY(pg_blocking_pids(pid))"
            ),
            {"kind": locktype, "holder": holder},
        )


async def _until_blocked(control, holder, locktype, task):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE
    while not await _blocked(control, holder, locktype):
        assert not task.done(), "the contending transaction did not wait"
        assert loop.time() < deadline, f"nothing waited on {locktype} behind {holder}"
        await asyncio.sleep(0.02)
    assert not task.done()


@asynccontextmanager
async def _held(store, lease, write):
    """Run ``write`` in an execution transaction, keep it open, yield its pid."""
    entered, release = asyncio.Event(), asyncio.Event()
    holder = []

    async def run():
        with execution_context(lease) if lease else _no_lease():
            async with store.transaction() as transaction:
                await write(transaction)
                holder.append(await _pid(transaction.session))
                entered.set()
                await release.wait()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), SETTLE)
        yield holder[0]
    finally:
        release.set()
        await asyncio.wait_for(task, SETTLE)


class _no_lease:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _rename(project, name):
    async def write(transaction):
        await transaction.update(Engagement, project, {"description": name})

    return write


async def test_projects_on_different_runtimes_do_not_wait_for_each_other(fleet):
    control, _, runtimes, leases = fleet
    async with _held(runtimes["alpha"], leases["alpha"], _rename("alpha", "open")):
        with execution_context(leases["beta"]):
            await asyncio.wait_for(
                runtimes["beta"].update(Engagement, "beta", {"description": "done"}),
                SETTLE,
            )
        assert (await control.get(Engagement, "beta")).description == "done"
        assert (await control.get(Engagement, "alpha")).description != "open"
    assert (await control.get(Engagement, "alpha")).description == "open"


async def test_one_runtime_still_runs_one_transaction_at_a_time(fleet, location):
    control, coordinator, runtimes, leases = fleet
    # Its runtime key orders a runtime's transactions, whether or not it owns
    # a project.
    await coordinator.register_runtime("runtime-idle", "fixture")
    idle = _execution_store(location, "runtime-idle")

    async def read(transaction):
        await transaction.session.execute(text("SELECT 1"))

    try:
        for store, lease in ((runtimes["alpha"], leases["alpha"]), (idle, None)):
            async with _held(store, lease, read) as holder:
                second = asyncio.create_task(store.get(ProviderProfile, "shared-a"))
                await _until_blocked(control, holder, "advisory", second)
            assert (await asyncio.wait_for(second, SETTLE)).id == "shared-a"
    finally:
        await _close(idle)


async def test_project_coordination_waits_for_its_open_transaction(fleet):
    control, coordinator, runtimes, leases = fleet
    async with _held(
        runtimes["alpha"], leases["alpha"], _rename("alpha", "open")
    ) as holder:

        async def fenced():
            async with coordinator.fenced(leases["alpha"]):
                pass

        claim = asyncio.create_task(fenced())
        # The ownership row the transaction locked orders the project's own
        # coordination, as it did under the single global key.
        await _until_blocked(control, holder, "transactionid", claim)
    await asyncio.wait_for(claim, SETTLE)


async def test_shared_rows_are_written_one_runtime_at_a_time(fleet):
    control, _, runtimes, leases = fleet

    async def alpha_write(transaction):
        await transaction.update(
            ProviderProfile, "shared-a", {"metadata": {"from": "alpha"}}
        )

    async with _held(runtimes["alpha"], leases["alpha"], alpha_write) as holder:
        with execution_context(leases["beta"]):
            beta = asyncio.create_task(
                runtimes["beta"].update(ProviderProfile, "shared-a", {"name": "beta"})
            )
        await _until_blocked(control, holder, "advisory", beta)
    # Beta read the row only after alpha committed, so neither change is lost
    # and beta's revision check passes.
    await asyncio.wait_for(beta, SETTLE)
    shared = await control.get(ProviderProfile, "shared-a")
    assert (shared.name, shared.metadata, shared.revision) == (
        "beta",
        {"from": "alpha"},
        3,
    )


async def test_opposite_order_shared_writes_do_not_deadlock(fleet):
    control, _, runtimes, leases = fleet
    alpha_first, beta_started, alpha_next = (asyncio.Event() for _ in range(3))

    holder = []

    async def alpha_writes():
        with execution_context(leases["alpha"]):
            async with runtimes["alpha"].transaction() as transaction:
                await transaction.update(
                    ProviderProfile, "shared-a", {"name": "alpha-a"}
                )
                holder.append(await _pid(transaction.session))
                alpha_first.set()
                await alpha_next.wait()
                await transaction.update(
                    ProviderProfile, "shared-b", {"metadata": {"alpha": True}}
                )

    async def beta_writes():
        with execution_context(leases["beta"]):
            async with runtimes["beta"].transaction() as transaction:
                beta_started.set()
                await transaction.update(
                    ProviderProfile, "shared-b", {"name": "beta-b"}
                )
                await transaction.update(
                    ProviderProfile, "shared-a", {"metadata": {"beta": True}}
                )

    alpha = asyncio.create_task(alpha_writes())
    await asyncio.wait_for(alpha_first.wait(), SETTLE)
    beta = asyncio.create_task(beta_writes())
    await asyncio.wait_for(beta_started.wait(), SETTLE)
    await _until_blocked(control, holder[0], "advisory", beta)
    # Alpha now writes the row beta wanted first; beta has not locked it.
    alpha_next.set()
    await asyncio.wait_for(asyncio.gather(alpha, beta), SETTLE)
    first = await control.get(ProviderProfile, "shared-a")
    second = await control.get(ProviderProfile, "shared-b")
    assert (first.name, first.metadata) == ("alpha-a", {"beta": True})
    assert (second.name, second.metadata) == ("beta-b", {"alpha": True})


async def test_read_then_write_of_a_shared_row_fires_once(fleet):
    control, _, runtimes, leases = fleet
    fired = []

    async def fire_once(project, hold=None):
        with execution_context(leases[project]):
            async with runtimes[project].transaction() as transaction:
                await transaction.lock_shared_rows()
                current = await transaction.session.get(EntityRow, "shared-b")
                if current.payload.get("metadata", {}).get("fired"):
                    return False
                await transaction.update(
                    ProviderProfile, "shared-b", {"metadata": {"fired": project}}
                )
                fired.append(project)
                if hold is not None:
                    hold[2].append(await _pid(transaction.session))
                    hold[0].set()
                    await hold[1].wait()
                return True

    hold = (asyncio.Event(), asyncio.Event(), [])
    alpha = asyncio.create_task(fire_once("alpha", hold))
    await asyncio.wait_for(hold[0].wait(), SETTLE)
    beta = asyncio.create_task(fire_once("beta"))
    await _until_blocked(control, hold[2][0], "advisory", beta)
    hold[1].set()
    assert await asyncio.wait_for(alpha, SETTLE) is True
    assert await asyncio.wait_for(beta, SETTLE) is False
    assert fired == ["alpha"]
    shared = await control.get(ProviderProfile, "shared-b")
    assert shared.metadata == {"fired": "alpha"}


async def test_cross_project_write_fails_without_waiting_for_its_owner(fleet):
    control, _, runtimes, leases = fleet
    async with _held(runtimes["beta"], leases["beta"], _rename("beta", "owner")):
        with execution_context(leases["alpha"]):
            with pytest.raises(NotFoundError):
                await asyncio.wait_for(
                    runtimes["alpha"].update(Engagement, "beta", {"description": "x"}),
                    SETTLE,
                )
            with pytest.raises(LeaseLost):
                await asyncio.wait_for(
                    runtimes["alpha"].create(
                        ChatTurn(
                            engagement_id="beta",
                            session_id="escape",
                            model="inert",
                            provider_profile_id="shared-a",
                        )
                    ),
                    SETTLE,
                )
    assert (await control.get(Engagement, "beta")).description == "owner"


async def test_work_batch_lock_excludes_every_execution_transaction(fleet):
    control, _, runtimes, leases = fleet
    # A batch waits for execution transactions already running...
    async with _held(
        runtimes["alpha"], leases["alpha"], _rename("alpha", "first")
    ) as holder:

        async def batch_lock():
            async with control.database.session() as session:
                await RuntimeWorkBatches._locks(None, session)

        batch = asyncio.create_task(batch_lock())
        await _until_blocked(control, holder, "advisory", batch)
    await asyncio.wait_for(batch, SETTLE)

    # ...and admits no new one, in any project, until it commits.
    entered, release = asyncio.Event(), asyncio.Event()
    batch_pid = []

    async def batch_hold():
        async with control.database.session() as session:
            await RuntimeWorkBatches._locks(None, session)
            batch_pid.append(await _pid(session))
            entered.set()
            await release.wait()

    holder = asyncio.create_task(batch_hold())
    try:
        await asyncio.wait_for(entered.wait(), SETTLE)
        with execution_context(leases["beta"]):
            blocked = asyncio.create_task(
                runtimes["beta"].update(Engagement, "beta", {"description": "after"})
            )
        await _until_blocked(control, batch_pid[0], "advisory", blocked)
    finally:
        release.set()
        await asyncio.wait_for(holder, SETTLE)
    await asyncio.wait_for(blocked, SETTLE)
    assert (await control.get(Engagement, "beta")).description == "after"


async def test_ownership_change_waits_for_the_owner_and_fences_it_after(fleet):
    control, coordinator, runtimes, leases = fleet
    async with _held(
        runtimes["alpha"], leases["alpha"], _rename("alpha", "kept")
    ) as holder:
        # Expiring and reclaiming the project serializes on the ownership row.
        # Ownership changes lock it FOR UPDATE: the owner's transactions hold
        # it key-shared, which a plain lease renewal does not wait for.
        async def reclaim():
            async with control.database.session() as session:
                await session.execute(
                    text(
                        "SELECT project_id FROM project_ownership "
                        "WHERE project_id = 'alpha' FOR UPDATE"
                    )
                )
                await session.execute(
                    text(
                        "UPDATE project_ownership SET lease_expires_at_ms = 0 "
                        "WHERE project_id = 'alpha'"
                    )
                )
                await session.commit()

        change = asyncio.create_task(reclaim())
        await _until_blocked(control, holder, "transactionid", change)
    await asyncio.wait_for(change, SETTLE)
    assert (await control.get(Engagement, "alpha")).description == "kept"
    with execution_context(leases["alpha"]):
        with pytest.raises(LeaseLost):
            await runtimes["alpha"].update(Engagement, "alpha", {"description": "x"})
    # Another project's runtime is unaffected.
    with execution_context(leases["beta"]):
        await asyncio.wait_for(
            runtimes["beta"].update(Engagement, "beta", {"description": "fine"}),
            SETTLE,
        )


async def test_handoff_waits_for_an_in_flight_source_write(host, location):
    _postgres_only(location)
    coordinator, control = host
    source = await worker(host, "v1")
    target = await worker(host, "v2")
    lease = await coordinator.coordination.claim_project("one", source)
    await coordinator.request_handoff("one", target)
    await coordinator.checkpoint(lease, checkpoint={}, blockers=[])
    source_store = _execution_store(location, source)
    target_store = _execution_store(location, target)
    try:
        async with _held(source_store, lease, _rename("one", "from source")) as holder:
            transfer = asyncio.create_task(coordinator.transfer("one"))
            await _until_blocked(control, holder, "transactionid", transfer)
            # The target's own transactions run meanwhile but see no project.
            assert (
                await asyncio.wait_for(target_store.list_entities(Engagement), SETTLE)
                == []
            )
        # The write committed after the transfer's snapshot, so that transfer
        # refuses its stale checkpoint (#1114) and moves nothing: the source
        # keeps the project and its fencing token, and the write is kept.
        with pytest.raises(CoordinationConflict):
            await asyncio.wait_for(transfer, SETTLE)
        assert (await control.get(Engagement, "one")).description == "from source"
        with execution_context(lease):
            assert (
                await source_store.get(Engagement, "one")
            ).description == "from source"
        # The source checkpoints again, as it does each second while a handoff
        # is pending, and the supervisor's retry moves the project with it.
        await coordinator.checkpoint(lease, checkpoint={}, blockers=[])
        moved = await asyncio.wait_for(coordinator.transfer("one"), SETTLE)
        assert (moved.runtime_id, moved.fencing_token) == (
            target,
            lease.fencing_token + 1,
        )
        with execution_context(lease):
            with pytest.raises(LeaseLost):
                await source_store.update(Engagement, "one", {"description": "late"})
        with execution_context(moved):
            assert (
                await target_store.get(Engagement, "one")
            ).description == "from source"
    finally:
        await _close(source_store, target_store)


async def _host_row_is_free(control):
    """Lock the deployment host row without waiting, as any host writer would."""
    async with control.database.session() as session:
        await session.execute(
            text("SELECT key FROM deployment_host WHERE key = 'host' FOR UPDATE NOWAIT")
        )


async def _until_host_row_is_free(control, task):
    """The host row frees within the bounded owner wait while ``task`` waits on.

    On the old lock order it stayed locked for the owner transaction's whole
    length, so this fails at the deadline instead.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while True:
        try:
            await _host_row_is_free(control)
            break
        except OperationalError:
            assert loop.time() < deadline, "the waiting writer kept the host row"
            await asyncio.sleep(0.05)
    assert not task.done()


async def test_a_waiting_transfer_leaves_the_deployment_host_free(host, location):
    """Transfer waits for the source's write without holding every host writer.

    The source's in-flight transaction holds its ownership row ``FOR KEY
    SHARE``, which the transfer's ``FOR UPDATE`` must wait for (up to the
    execution transaction bound). While it waits, the single deployment host
    row must stay free: handoff phases, admission and deployment operations
    all write it, and each waiter would hold one of the supervisor's few
    pooled connections.
    """
    _postgres_only(location)
    coordinator, control = host
    source = await worker(host, "v1")
    target = await worker(host, "v2")
    lease = await coordinator.coordination.claim_project("one", source)
    await coordinator.request_handoff("one", target)
    await coordinator.checkpoint(lease, checkpoint={}, blockers=[])
    source_store = _execution_store(location, source)

    async def read(transaction):
        # Every execution transaction key-shares its ownership rows at BEGIN;
        # a read keeps the project's checkpoint unchanged for the transfer.
        await transaction.session.execute(text("SELECT 1"))

    try:
        async with _held(source_store, lease, read) as holder:
            transfer = asyncio.create_task(coordinator.transfer("one"))
            await _until_blocked(control, holder, "transactionid", transfer)
            # The transfer keeps waiting for the owner, without the host row.
            await _until_host_row_is_free(control, transfer)
            await asyncio.wait_for(coordinator.resume_after_shutdown(), 3)
            claimed = await asyncio.wait_for(
                coordinator.coordination.claim_project("two", target), 3
            )
            assert claimed.project_id == "two"
            assert not transfer.done()
        moved = await asyncio.wait_for(transfer, SETTLE)
        assert (moved.runtime_id, moved.fencing_token) == (
            target,
            lease.fencing_token + 1,
        )
    finally:
        await _close(source_store)


async def test_a_key_shared_owner_never_pins_the_host_row(host, location):
    """Any transaction key-sharing an ownership row leaves host writers free."""
    _postgres_only(location)
    coordinator, control = host
    source = await worker(host, "v1")
    target = await worker(host, "v2")
    await coordinator.coordination.claim_project("one", source)
    entered, release = asyncio.Event(), asyncio.Event()
    other = Database(location, bootstrap=False, pool_settings=_pool())

    async def key_share():
        async with other.session() as session:
            try:
                await session.execute(
                    text(
                        "SELECT project_id FROM project_ownership "
                        "WHERE project_id = 'one' FOR KEY SHARE"
                    )
                )
                entered.set()
                await release.wait()
            finally:
                await session.rollback()

    holder = asyncio.create_task(key_share())
    try:
        await asyncio.wait_for(entered.wait(), SETTLE)
        request = asyncio.create_task(coordinator.request_handoff("one", target))
        await _until_host_row_is_free(control, request)
        await asyncio.wait_for(coordinator.resume_after_shutdown(), 3)
    finally:
        release.set()
        await asyncio.wait_for(holder, SETTLE)
        await other.dispose()
    await asyncio.wait_for(request, SETTLE)
    async with control.database.session() as session:
        handoff = await session.get(ProjectHandoffRow, "one")
    assert (handoff.target_runtime_id, handoff.phase) == (target, "requested")


async def test_raw_writes_take_the_shared_row_key_only_for_shared_rows(fleet):
    control, _, runtimes, leases = fleet

    async def alpha_write(transaction):
        await transaction.update(ProviderProfile, "shared-a", {"name": "held"})

    async def raw_update(entity_id):
        with execution_context(leases["beta"]):
            async with runtimes["beta"].transaction() as transaction:
                await transaction.session.execute(
                    update(EntityRow)
                    .where(EntityRow.id == entity_id)
                    .values(updated_at=utc_now())
                )

    async with _held(runtimes["alpha"], leases["alpha"], alpha_write) as holder:
        # A project row never waits for another project's shared-row write.
        await asyncio.wait_for(raw_update("beta"), SETTLE)
        shared = asyncio.create_task(raw_update("shared-b"))
        await _until_blocked(control, holder, "advisory", shared)
    await asyncio.wait_for(shared, SETTLE)


async def test_a_shared_row_loaded_earlier_is_read_again_before_its_update(fleet):
    control, _, runtimes, leases = fleet
    loaded, changed = asyncio.Event(), asyncio.Event()

    async def beta_writes():
        with execution_context(leases["beta"]):
            async with runtimes["beta"].transaction() as transaction:
                early = await transaction.session.get(EntityRow, "shared-a")
                loaded.set()
                await changed.wait()
                await transaction.update(ProviderProfile, "shared-b", {"name": "b"})
                await transaction.update(ProviderProfile, "shared-a", {"name": "beta"})
                return early

    beta = asyncio.create_task(beta_writes())
    await asyncio.wait_for(loaded.wait(), SETTLE)
    try:
        # Bounded, so a regression to one global key fails instead of hanging.
        with execution_context(leases["alpha"]):
            await asyncio.wait_for(
                runtimes["alpha"].update(
                    ProviderProfile, "shared-a", {"metadata": {"from": "alpha"}}
                ),
                SETTLE,
            )
    finally:
        changed.set()
    await asyncio.wait_for(beta, SETTLE)
    shared = await control.get(ProviderProfile, "shared-a")
    assert (shared.name, shared.metadata) == ("beta", {"from": "alpha"})


async def test_shared_row_order_is_a_no_op_outside_postgres_workers(location, tmp_path):
    control = NebulaStore(Database(location, pool_settings=_pool()))
    runtime = None
    try:
        await control.create(Engagement(id="alpha", name="alpha"))
        coordinator = RuntimeCoordination(control.database)
        await coordinator.register_runtime("runtime-alpha", "fixture")
        lease = await coordinator.claim_project("alpha", "runtime-alpha")
        runtime = _execution_store(location, "runtime-alpha")
        async with control.transaction() as transaction:
            assert await transaction.lock_shared_rows() is False
        with execution_context(lease):
            async with runtime.transaction() as transaction:
                took = await transaction.lock_shared_rows()
                again = await transaction.lock_shared_rows()
        # SQLite's BEGIN IMMEDIATE already admits one execution writer.
        assert (took, again) == (isinstance(location, str), False)
    finally:
        await _close(*([runtime] if runtime else []), control)


# hashtext('operation:' || COLLIDING_OPERATION) equals the execution key itself.
COLLIDING_OPERATION = "6f1c2d3e-4a5b-4c6d-8e7f-00002f6543dd"


async def test_an_id_hashing_to_the_execution_key_never_upgrades_it(fleet):
    control, _, runtimes, leases = fleet
    async with control.database.session() as session:
        collision = await session.scalar(
            text(
                "SELECT hashtext('operation:' || :id) = "
                "hashtext('nebula:execution-sql:v1')"
            ),
            {"id": COLLIDING_OPERATION},
        )
    assert collision
    alpha = runtimes["alpha"]
    entered, go = asyncio.Event(), asyncio.Event()
    holder = []

    async def first():
        with execution_context(leases["alpha"]):
            async with alpha.transaction() as transaction:
                await transaction.update(Engagement, "alpha", {"description": "1"})
                holder.append(await _pid(transaction.session))
                entered.set()
                await go.wait()
                # Held shared since BEGIN; an exclusive request on the same
                # key would deadlock with the waiter below.
                await transaction.lock_operation_stream(COLLIDING_OPERATION)

    async def second():
        with execution_context(leases["alpha"]):
            await alpha.update(Engagement, "alpha", {"tags": ["two"]})

    one = asyncio.create_task(first())
    await asyncio.wait_for(entered.wait(), SETTLE)
    two = asyncio.create_task(second())
    await _until_blocked(control, holder[0], "advisory", two)
    go.set()
    await asyncio.wait_for(asyncio.gather(one, two), SETTLE)


@pytest.mark.parametrize("existing", [True, False])
async def test_two_anchor_projects_record_the_global_butler_check_once(
    location, tmp_path, monkeypatch, existing
):
    import nebula.v3.butler_recovery as butler_recovery
    from datetime import timedelta
    from nebula.v3.butler_authority import policy_id
    from nebula.v3.butler_oversight import project_state_id
    from nebula.v3.butler_recovery import ButlerRecoveryService, GLOBAL_STATE_ID
    from nebula.v3.domain import (
        ButlerAuthorityPolicy,
        ButlerGlobalState,
        ButlerProjectState,
        ChatSession,
    )

    _postgres_only(location)
    folder = tmp_path / ".butler"
    folder.mkdir()
    (folder / "BUTLER.md").write_text("Check idle work.", encoding="utf-8")
    control = NebulaStore(Database(location, pool_settings=_pool()))
    runtimes = {}
    try:
        provider = await control.create(
            ProviderProfile(name="Fixture", provider_type="ollama", is_local=True)
        )
        worker_id = "worker-1"
        for project in ("alpha", "beta"):
            await control.create(Engagement(id=project, name=project))
            await control.create(
                ButlerAuthorityPolicy(
                    id=policy_id(project), engagement_id=project, authority="act"
                )
            )
            await control.create(
                ButlerProjectState(
                    id=project_state_id(project),
                    engagement_id=project,
                    lease_owner=worker_id,
                    lease_expires_at=utc_now() + timedelta(minutes=10),
                )
            )
            await control.create(
                ChatSession(
                    engagement_id=project,
                    title="Butler",
                    model="fixture-model",
                    provider_profile_id=provider.id,
                    metadata={"control_assistant": True},
                )
            )
        if existing:
            await control.create(
                ButlerGlobalState(
                    id=GLOBAL_STATE_ID,
                    last_periodic_at=utc_now() - timedelta(hours=1),
                    last_project_id="alpha",
                )
            )
        coordinator = RuntimeCoordination(control.database)
        leases = {}
        for project in ("alpha", "beta"):
            runtime_id = "runtime-" + project
            await coordinator.register_runtime(runtime_id, "fixture")
            leases[project] = await coordinator.claim_project(project, runtime_id)
            runtimes[project] = _execution_store(location, runtime_id)

        # Each worker sees only its own project, so both act as the anchor.
        # Hold the first recorder until the second has also read, if it can.
        arrived, both = [], asyncio.Event()
        original = butler_recovery._append_project_event

        async def gated(*args, **kwargs):
            arrived.append(1)
            if len(arrived) >= 2:
                both.set()
            try:
                await asyncio.wait_for(both.wait(), 2.0)
            except TimeoutError:
                pass
            return await original(*args, **kwargs)

        monkeypatch.setattr(butler_recovery, "_append_project_event", gated)

        async def fire(project):
            service = ButlerRecoveryService(
                runtimes[project], instructions_root=tmp_path
            )
            with execution_context(leases[project]):
                assert await service._global_anchor() == project
                return await service.fire_global_periodic_check(project, worker_id)

        results = await asyncio.wait_for(
            asyncio.gather(fire("alpha"), fire("beta")), 30
        )
        assert sorted(results) == [False, True]
        assert len(arrived) == 1
    finally:
        await _close(*runtimes.values(), control)


async def test_a_read_only_read_runs_while_its_runtime_holds_a_write(fleet):
    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    async with _held(alpha, leases["alpha"], _rename("alpha", "open")):
        # The writer holds alpha's runtime key; a read-only read does not
        # queue behind it and sees the last committed state. (Before Python
        # 3.12 wait_for runs its own task, which would take the writer path.)
        with execution_context(leases["alpha"]), alpha.database.read_only():
            async with asyncio.timeout(SETTLE):
                read = await alpha.get(Engagement, "alpha")
        assert read.description != "open"
    assert (await control.get(Engagement, "alpha")).description == "open"


async def test_turn_history_reads_committed_steps_while_a_writer_is_open(fleet):
    from nebula.v3.chat_turn_ledger import ChatTurnLedger

    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    lease = leases["alpha"]
    turn = await control.create(
        ChatTurn(
            engagement_id="alpha",
            session_id="synthetic-chat",
            provider_profile_id="shared-a",
            model="model-a",
        )
    )
    ledger = ChatTurnLedger(alpha.database)
    first = {"step": 0, "name": "first", "status": "complete"}
    second = {"step": 1, "name": "second", "status": "complete"}

    async def append_second(_transaction):
        assert await ledger.append(turn.id, second) == 2

    with execution_context(lease):
        assert await ledger.append(turn.id, first) == 1
        async with _held(alpha, lease, append_second):
            async with asyncio.timeout(2):
                assert await ledger.history_snapshot(turn) == (1, [first])
        assert await ledger.history_snapshot(turn) == (2, [first, second])


@pytest.mark.parametrize("operator_rename", [False, True])
async def test_conversation_naming_reads_bypass_writer_lock(
    fleet, monkeypatch, operator_rename
):
    from unittest.mock import AsyncMock

    from nebula.v3.chat import ChatService, PreparedChat
    from nebula.v3.domain import ChatMessage, ChatSession
    from nebula.v3.providers import ModelProvider, ModelRequest, ModelResponse

    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    lease = leases["alpha"]
    session = await control.create(
        ChatSession(
            engagement_id="alpha",
            title="Fallback title",
            provider_profile_id="shared-a",
            model="model-a",
        )
    )
    await control.create(
        ChatMessage(
            engagement_id="alpha",
            session_id=session.id,
            sequence=1,
            role="user",
            content="Review the synthetic document.",
        )
    )
    provider = AsyncMock(spec=ModelProvider)
    provider.complete.return_value = ModelResponse(
        provider_id="shared-a", model="model-a", text="Synthetic Document Review"
    )
    prepared = PreparedChat(
        provider=provider,
        provider_profile=await control.get(ProviderProfile, "shared-a"),
        model_request=ModelRequest(messages=[]),
        resolved_model="model-a",
        citations=[],
        engagement_id="alpha",
        session=session,
        pending_session=None,
        stored_messages=[],
        new_messages=[],
    )
    service = ChatService(alpha)
    saving = asyncio.Event()
    update_session = alpha.update

    async def observe_save(*args, **kwargs):
        saving.set()
        return await update_session(*args, **kwargs)

    monkeypatch.setattr(alpha, "update", observe_save)
    changes = {"metadata": {"updated_elsewhere": True}}
    if operator_rename:
        changes["title"] = "Operator title"
        changes["metadata"]["initial_title_state"] = "operator"

    async def change_session(transaction):
        await transaction.update(ChatSession, session.id, changes)

    try:
        with execution_context(lease):
            async with _held(alpha, lease, change_session) as holder:
                async with asyncio.timeout(2):
                    await service._start_initial_naming(prepared)
                    await saving.wait()
                    naming = next(iter(service._naming_tasks))
                    await _until_blocked(control, holder, "advisory", naming)
            await asyncio.wait_for(naming, SETTLE)
    finally:
        await service.shutdown()

    provider.complete.assert_awaited_once()
    request = provider.complete.await_args.args[0]
    assert "Review the synthetic document." in request.messages[0].content
    saved = await control.get(ChatSession, session.id)
    assert saved.metadata["updated_elsewhere"] is True
    assert saved.title == (
        "Operator title" if operator_rename else "Synthetic Document Review"
    )
    assert saved.metadata["initial_title_state"] == (
        "operator" if operator_rename else "generated"
    )


@pytest.mark.parametrize("operation", ["queue_position", "admission_preflight"])
async def test_provider_queue_reads_run_during_an_open_write(
    fleet, monkeypatch, operation
):
    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    lease = leases["alpha"]
    turn = await control.create(
        ChatTurn(
            engagement_id="alpha",
            session_id="synthetic-chat",
            provider_profile_id="shared-a",
            model="model-a",
            status=ChatTurnStatus.QUEUED,
        )
    )
    scheduler = ProviderScheduler(alpha, worker_id=lease.runtime_id)
    preflight_done = asyncio.Event()
    commit = scheduler._commit_admission

    async def observe_commit(*args):
        preflight_done.set()
        return await commit(*args)

    if operation == "admission_preflight":
        monkeypatch.setattr(scheduler, "_commit_admission", observe_commit)

    with execution_context(lease):
        await scheduler.enqueue(turn)
        pending = None
        try:
            async with _held(alpha, lease, _rename("alpha", "open")) as holder:
                async with asyncio.timeout(2):
                    if operation == "queue_position":
                        assert await scheduler.position(turn.id) == 1
                    else:
                        pending = asyncio.create_task(scheduler.admit(turn.id))
                        await preflight_done.wait()
                        await _until_blocked(control, holder, "advisory", pending)
            if pending is not None:
                admission = await asyncio.wait_for(pending, SETTLE)
                try:
                    assert (await control.get(ChatTurn, turn.id)).status == (
                        ChatTurnStatus.ROUTING
                    )
                finally:
                    await admission.release(turn.id)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


async def test_a_write_in_a_read_only_scope_is_refused(fleet, location):
    control, _, _, leases = fleet
    # One pooled connection: the read-only flag must not reach the next writer.
    alpha = NebulaStore(
        Database(
            location,
            bootstrap=False,
            execution_runtime_id="runtime-alpha",
            pool_settings=PoolSettings(5, 12, 2, 1),
        )
    )
    try:
        with execution_context(leases["alpha"]):
            with alpha.database.read_only():
                async with alpha.database.session() as session:
                    assert tuple(
                        (
                            await session.execute(
                                text(
                                    "SELECT current_setting('transaction_read_only'), "
                                    "current_setting('transaction_isolation')"
                                )
                            )
                        ).one()
                    ) == ("on", "repeatable read")
                with pytest.raises(ReadOnlyExecutionWrite):
                    await alpha.update(Engagement, "alpha", {"description": "no"})
                # A task the scope starts keeps the ordinary writer path.
                await asyncio.wait_for(
                    asyncio.create_task(
                        alpha.update(Engagement, "alpha", {"description": "child"})
                    ),
                    SETTLE,
                )
            await alpha.update(Engagement, "alpha", {"tags": ["after"]})
        saved = await control.get(Engagement, "alpha")
        assert (saved.description, saved.tags) == ("child", ["after"])
    finally:
        await _close(alpha)


async def test_an_ownership_change_does_not_wait_for_a_read_and_fences_after(fleet):
    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    payload = select(EntityRow.payload).where(EntityRow.id == "alpha")
    with execution_context(leases["alpha"]), alpha.database.read_only():
        async with alpha.database.session() as reading:
            before = await reading.scalar(payload)
            # Readers lock no ownership row, so overlapping polls can never
            # starve a claim, transfer or retirement.
            async with control.database.session() as session:
                await session.execute(
                    text(
                        "SELECT project_id FROM project_ownership "
                        "WHERE project_id = 'alpha' FOR UPDATE NOWAIT"
                    )
                )
                await session.execute(
                    text(
                        "UPDATE project_ownership SET lease_expires_at_ms = 0 "
                        "WHERE project_id = 'alpha'"
                    )
                )
            await control.update(Engagement, "alpha", {"description": "moved"})
            # The read in flight keeps the snapshot it was admitted with.
            assert await reading.scalar(payload) == before
        # Its next transaction is fenced, as every reader's is.
        with pytest.raises(LeaseLost):
            await alpha.get(Engagement, "alpha")


async def test_prepared_activity_batch_uses_one_fenced_writer_transaction(fleet):
    control, _, runtimes, leases = fleet
    store = runtimes["alpha"]
    events = [
        OperationEvent(
            operation_id="inert-turn",
            operation_kind="harness_turn",
            engagement_id="alpha",
            sequence=1,
            event_type=kind,
        )
        for kind in ("harness.turn_status", "harness.status")
    ]

    def writer_holds():
        operations = store.database.performance.snapshot()["operations"]
        return next(
            (
                row["count"]
                for row in operations
                if row["operation"] == "db.runtime_key.hold"
            ),
            0,
        )

    with execution_context(leases["alpha"]):
        # Initialize before measuring so bootstrap work does not count as an append.
        await store.database.initialize()
        before = writer_holds()
        saved = await store.append_prepared_events(events)
        assert writer_holds() - before == 1
        with pytest.raises(CoordinationConflict):
            await store.append_prepared_events(
                [event.model_copy(update={"engagement_id": "beta"}) for event in events]
            )
    assert [event.sequence for event in saved] == [1, 2]
    replay = await control.replay_operation_events("inert-turn")
    assert [event.id for event in replay] == [event.id for event in saved]


async def test_writer_key_wait_and_hold_are_recorded_by_call_site(fleet, monkeypatch):
    """/diagnostics/performance names the code that held a runtime's writer
    key, and how long the next writer waited for it."""
    from nebula.v3.chat_turn_ledger import ChatTurnLedger

    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    turn = await control.create(
        ChatTurn(
            engagement_id="alpha",
            session_id="synthetic-chat",
            provider_profile_id="shared-a",
            model="model-a",
        )
    )
    ledger = ChatTurnLedger(alpha.database)
    real = ChatTurnLedger._stored_payload

    async def slow(*args):
        # Work inside append's transaction, after it took the key.
        await asyncio.sleep(0.3)
        return await real(*args)

    monkeypatch.setattr(ChatTurnLedger, "_stored_payload", staticmethod(slow))
    with execution_context(leases["alpha"]):
        first = asyncio.create_task(
            ledger.append(turn.id, {"step": 0, "name": "probe", "status": "complete"})
        )
        await asyncio.sleep(0.05)
        second = asyncio.create_task(
            ledger.append(turn.id, {"step": 1, "name": "probe", "status": "complete"})
        )
        await asyncio.wait_for(asyncio.gather(first, second), SETTLE)

    snapshot = alpha.database.performance.snapshot()
    operations = {item["operation"]: item for item in snapshot["operations"]}
    held = operations["db.runtime_key.hold.chat_turn_ledger.py:append"]
    assert held["count"] >= 2
    assert held["max_ms"] >= 300
    assert operations["db.runtime_key.hold"]["count"] >= held["count"]
    # The second append waited for the first to commit.
    assert operations["db.runtime_key.wait"]["max_ms"] >= 150
    slow_holds = [
        record
        for record in snapshot["recent_slow"]
        if record["operation"] == "db.runtime_key.hold"
    ]
    assert slow_holds
    assert all(
        record["source"].startswith("nebula/v3/chat_turn_ledger.py:")
        and record["source"].endswith(":append")
        for record in slow_holds
    )


async def test_direct_writer_key_uses_the_frozen_connection_call_site(fleet):
    _, _, runtimes, leases = fleet
    database = runtimes["alpha"].database
    namespace = {"select": select, "EntityRow": EntityRow}
    exec(
        compile(
            """async def open_writer(database):
    return await database.connect()

async def read_after_reuse(database):
    async with database.session() as session:
        await session.execute(select(EntityRow.id).limit(1))
""",
            "nebula/v3/lock_fixture.py",
            "exec",
        ),
        namespace,
    )
    with execution_context(leases["alpha"]):
        connection = await namespace["open_writer"](database)
        try:
            await connection.execute(select(EntityRow.id).limit(1))
            await connection.commit()
        finally:
            await connection.close()
        await namespace["read_after_reuse"](database)

    operations = {
        item["operation"]: item
        for item in database.performance.snapshot()["operations"]
    }
    assert operations["db.runtime_key.hold.lock_fixture.py:open_writer"]["count"] == 1
    assert (
        operations["db.runtime_key.hold.lock_fixture.py:read_after_reuse"]["count"] == 1
    )


async def test_an_event_history_purge_does_not_wait_for_or_hold_the_runtime_key(
    fleet,
):
    """Deleting a chat's events takes minutes; the project keeps working."""
    control, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    await control.create(
        ChatTurn(
            id="live-turn",
            engagement_id="alpha",
            session_id="chat",
            provider_profile_id="shared-a",
            model="inert",
            status=ChatTurnStatus.COMPLETE,
        )
    )
    for owner in ("gone-turn", "live-turn"):
        await control.append_event(owner, "tool.proposed")
    for project in ("alpha", "beta"):
        await control.append_operation_event(
            "gone-" + project, "harness_turn", project, "harness.completed"
        )

    async def purge(*owners):
        with execution_context(leases["alpha"]):
            return await purge_event_history(alpha.database, owner_ids=owners)

    async with _held(alpha, leases["alpha"], _rename("alpha", "open")):
        # The runtime's own open write neither blocks the purge nor is needed.
        report = await asyncio.wait_for(
            purge("gone-turn", "gone-alpha", "gone-beta"), SETTLE
        )
    assert (report.run_events, report.operation_events) == (1, 1)
    # Another project's history, and history that still has its owner, stay.
    assert len(await control.replay_operation_events("gone-beta")) == 1
    assert (await purge("live-turn")).run_events == 0
    async with control.database.session() as session:
        assert (await session.scalar(text("SELECT count(*) FROM run_events"))) == 1


async def test_a_purge_transaction_may_only_delete_events(fleet):
    _, _, runtimes, leases = fleet
    alpha = runtimes["alpha"]
    with execution_context(leases["alpha"]), alpha.database.purging_history():
        for statement in (
            delete(EntityRow).where(EntityRow.id == "alpha"),
            update(EntityRow).values(revision=9),
            select(EntityRow.id),
        ):
            with pytest.raises(CoordinationConflict):
                async with alpha.database.session() as session:
                    await session.execute(statement)
