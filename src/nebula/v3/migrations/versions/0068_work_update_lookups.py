"""Index work updates by their work item and by the chat that wrote them.

Reading a work item's newest updates walked every update of the project and
parsed each payload, inside the transaction every other write of that project
waits for. On a large project with a cold cache that took over a minute.

Index-only and additive: no column or payload change, so older code keeps
reading and writing the same rows and the database maintains the indexes for
every writer. PostgreSQL builds them concurrently, so writers are not blocked
while they build; an invalid index left by an interrupted build is replaced.
"""

from alembic import op
import sqlalchemy as sa

revision = "0068_work_update_lookups"
down_revision = "0067_open_project_jobs"
branch_labels = None
depends_on = None

# (index, payload key): the expressions query_predicates.work_update_lookup
# renders, then the newest-first order those reads ask for.
INDEXES = (
    ("ix_entities_work_update_item", "item_id"),
    ("ix_entities_work_update_source", "source_session_id"),
)
INVALID = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name "
    "AND c.relnamespace = current_schema()::regnamespace"
)


def _statement(name: str, key: str, dialect: str, prefix: str = "") -> str:
    value = (
        f"json_extract(payload, '$.{key}')"
        if dialect == "sqlite"
        else f"json_extract_path_text(payload, '{key}')"
    )
    return (
        f"CREATE INDEX {prefix}IF NOT EXISTS {name} ON entities "
        f"(({value}), created_at, id) WHERE kind = 'work_updates'"
    )


def _build_concurrently(connection: sa.Connection) -> None:
    for name, key in INDEXES:
        if connection.scalar(INVALID, {"name": name}):
            connection.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        connection.exec_driver_sql(_statement(name, key, "postgresql", "CONCURRENTLY "))


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        for name, key in INDEXES:
            op.execute(_statement(name, key, "sqlite"))
        return
    if connection.scalar(sa.text("SELECT NOT EXISTS (SELECT 1 FROM entities)")):
        # A new or copy-target schema: nothing to scan, and the build stays
        # inside the caller's all-or-nothing transaction.
        for name, key in INDEXES:
            op.execute(_statement(name, key, "postgresql"))
        return
    # CONCURRENTLY cannot run inside a transaction. Migrations before this
    # one are committed first; a failed build leaves this revision unapplied
    # and the next run replaces any invalid index.
    context = op.get_context()
    if getattr(context, "_transaction", None) is not None:
        with context.autocommit_block():
            _build_concurrently(connection)
        return
    # Core's bootstrap runs migrations inside its own transaction, which
    # Alembic's autocommit block refuses; commit it here and reopen it after.
    connection.commit()
    previous = connection.get_isolation_level()
    connection.execution_options(isolation_level="AUTOCOMMIT")
    try:
        _build_concurrently(connection)
    finally:
        connection.execution_options(isolation_level=previous)
        connection.begin()


def downgrade() -> None:
    for name, _key in reversed(INDEXES):
        op.drop_index(name, table_name="entities")
