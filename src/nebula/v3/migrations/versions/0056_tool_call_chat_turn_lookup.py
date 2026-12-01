"""Index tool calls by their chat turn.

Restart and stalled-wait recovery read one chat turn's tool calls by
``chat_turn_id`` across projects. With only the kind index, each read parsed
every tool call's payload, which takes tens of seconds on a long-lived Core.

Index-only and additive: no column or payload change, so older code keeps
reading and writing the same rows and the database maintains the index for
every writer. PostgreSQL builds it concurrently, so writers are not blocked
while it builds; an invalid index left by an interrupted build is replaced.
"""

from alembic import op
import sqlalchemy as sa

revision = "0056_tool_call_chat_turn_lookup"
down_revision = "0055_deployment_receipt_action"
branch_labels = None
depends_on = None

INDEX = "ix_entities_tool_call_chat_turn"
# The exact expressions query_predicates.tool_call_chat_turn renders.
POSTGRESQL = (
    "CREATE INDEX {concurrently}IF NOT EXISTS " + INDEX + " ON entities "
    "(json_extract_path_text(payload, 'chat_turn_id')) "
    "WHERE kind = 'tool_calls'"
)
SQLITE = (
    f"CREATE INDEX IF NOT EXISTS {INDEX} ON entities "
    "(json_extract(payload, '$.chat_turn_id')) "
    "WHERE kind = 'tool_calls'"
)
INVALID = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name "
    "AND c.relnamespace = current_schema()::regnamespace"
)


def _build_concurrently(connection: sa.Connection) -> None:
    if connection.scalar(INVALID, {"name": INDEX}):
        connection.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    connection.exec_driver_sql(POSTGRESQL.format(concurrently="CONCURRENTLY "))


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        op.execute(SQLITE)
        return
    if connection.scalar(sa.text("SELECT NOT EXISTS (SELECT 1 FROM entities)")):
        # A new or copy-target schema: nothing to scan, and the build stays
        # inside the caller's all-or-nothing transaction.
        op.execute(POSTGRESQL.format(concurrently=""))
        return
    # CONCURRENTLY cannot run inside a transaction. Migrations before this
    # one are committed first; a failed build leaves this revision unapplied
    # and the next run replaces the invalid index.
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
    op.drop_index(INDEX, table_name="entities")
