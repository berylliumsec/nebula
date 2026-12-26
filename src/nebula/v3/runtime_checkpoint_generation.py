"""Optimistic checkpoint validation without holding an ownership lease lock.

The migration's triggers advance these counters in the same transaction as
every checkpoint input change, including changes made by retained releases.
A missing counter means zero; counters are never deleted on project removal.
"""

from sqlalchemy import BigInteger, String, column, exists, literal, select, table
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .database import ProjectOwnershipRow
from .runtime_coordination import CoordinationConflict


_generations = table(
    "project_checkpoint_generations",
    column("project_id", String(200)),
    column("generation", BigInteger),
)


async def read_checkpoint_generation(session, project_id: str) -> int:
    """Read the generation before/after a checkpoint's statement snapshot."""
    value = await session.scalar(
        select(_generations.c.generation).where(_generations.c.project_id == project_id)
    )
    return 0 if value is None else int(value)


async def lock_checkpoint_generation(session, project_id: str) -> int:
    """Lock the final generation until checkpoint publication commits.

    The caller must first acquire its normal ownership fence, then compare
    this value with both surrounding scan reads. This ordering matches writers
    that acquire ownership before their input-change triggers run. SQLite's
    caller must already hold BEGIN IMMEDIATE, as normal fenced writes do.
    """
    insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    await session.execute(
        insert(_generations)
        .values(project_id=project_id, generation=0)
        .on_conflict_do_nothing(index_elements=["project_id"])
    )
    value = await session.scalar(
        select(_generations.c.generation)
        .where(_generations.c.project_id == project_id)
        .with_for_update()
    )
    assert value is not None
    return int(value)


async def assert_checkpoint_generation(session, project_id: str, expected: int) -> None:
    """Keep the scanned project stable through the caller's fenced commit."""
    if await lock_checkpoint_generation(session, project_id) != expected:
        raise CoordinationConflict(
            "Project state changed during checkpoint; retry with a fresh snapshot"
        )


async def order_host_writes(session, project_id: str) -> None:
    """Take the project's counter before the first row a host unit locks.

    The triggers lock the counter after the row they follow, and keep it until
    commit. A unit writing two rows therefore holds it when it asks for the
    second, while a unit that already locked that row waits for the counter:
    PostgreSQL ends one of them as a deadlock. Taking it first makes such
    units run in turn. The counter's value does not change.

    An execution worker's transactions already run one at a time. A project a
    worker owns keeps the triggers' order, which its worker uses too.
    """
    if session.bind is None or session.bind.dialect.name != "postgresql":
        return
    connection = (await session.connection()).sync_connection
    if connection is None or connection.info.get("execution_owned") is not None:
        return
    unowned = select(literal(project_id), literal(0)).where(
        ~exists().where(
            ProjectOwnershipRow.project_id == project_id,
            ProjectOwnershipRow.runtime_id.is_not(None),
        )
    )
    await session.execute(
        pg_insert(_generations)
        .from_select(["project_id", "generation"], unowned)
        .on_conflict_do_update(
            index_elements=["project_id"],
            set_={"generation": _generations.c.generation},
        )
    )
