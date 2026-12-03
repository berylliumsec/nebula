"""Index messages by subagent, direction and delivery status.

The partial expression index lets a wait or parent update read its own
subagents' messages without scanning the project's historical payloads.
This is additive and backward compatible. PostgreSQL builds it concurrently
on populated schemas and replaces an invalid index on retry.
"""

from alembic import op
import sqlalchemy as sa

revision = "0059_subagent_message_lookup"
down_revision = "0058_state_audit_observations"
branch_labels = None
depends_on = None

INDEX = "ix_entities_subagent_message_lookup"
POSTGRESQL = (
    "CREATE INDEX {concurrently}IF NOT EXISTS " + INDEX + " ON entities "
    "(json_extract_path_text(payload, 'subagent_id'), "
    "json_extract_path_text(payload, 'direction'), "
    "json_extract_path_text(payload, 'status')) "
    "WHERE kind = 'chat_subagent_messages'"
)
SQLITE = (
    f"CREATE INDEX IF NOT EXISTS {INDEX} ON entities "
    "(json_extract(payload, '$.subagent_id'), json_extract(payload, '$.direction'), "
    "json_extract(payload, '$.status')) "
    "WHERE kind = 'chat_subagent_messages'"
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
