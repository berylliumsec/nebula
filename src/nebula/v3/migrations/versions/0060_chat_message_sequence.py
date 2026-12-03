"""Add an indexed PostgreSQL order for durable transcript sequences."""

from alembic import op
import sqlalchemy as sa

revision = "0060_chat_message_sequence"
down_revision = "0059_subagent_message_lookup"
branch_labels = None
depends_on = None

INDEX = "ix_entities_chat_message_sequence"
POSTGRESQL = (
    "CREATE INDEX {concurrently}IF NOT EXISTS " + INDEX + " ON entities "
    "(chat_session_id, nebula_chat_message_sequence(payload), created_at, id) "
    "WHERE kind = 'chat_messages'"
)

# PostgreSQL's JSON column accepts escaped NULs, for example in old message
# content, but extracting another field from that JSON raises an error. The
# fallback normalizes only the temporary input to sequence extraction. A broken
# sequence has no position in a transcript and must not stop index maintenance.
SEQUENCE_FUNCTION = r"""
CREATE OR REPLACE FUNCTION nebula_chat_message_sequence(document json)
RETURNS numeric LANGUAGE plpgsql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $$
DECLARE
    value text;
BEGIN
    BEGIN
        value := json_extract_path_text(document, 'sequence');
    EXCEPTION WHEN untranslatable_character THEN
        value := json_extract_path_text(
            replace(document::text, E'\\u0000', E'\\ufffd')::json, 'sequence'
        );
    END;
    IF value ~ '^[[:space:]]*[+]?[0-9]{1,100}[[:space:]]*$' THEN
        RETURN value::numeric;
    END IF;
    RETURN NULL;
EXCEPTION WHEN data_exception THEN
    RETURN NULL;
END
$$
"""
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
        return
    op.execute(SEQUENCE_FUNCTION)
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
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index(INDEX, table_name="entities")
        op.execute("DROP FUNCTION nebula_chat_message_sequence(json)")
