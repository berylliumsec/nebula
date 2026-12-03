"""Seek to the latest context snapshot for a project and owner.

The index reads the existing JSON envelope, so old workers' writes and
snapshots saved before the migration are immediately visible. PostgreSQL
builds the index concurrently on populated schemas.
"""

from alembic import op
import sqlalchemy as sa

revision = "0063_context_snapshot_latest"
down_revision = "0062_actionable_chat_queues"
branch_labels = None
depends_on = None

INDEX = "ix_entities_context_snapshot_latest"
POSTGRESQL = (
    "CREATE INDEX {concurrently}IF NOT EXISTS " + INDEX + " ON entities "
    "(engagement_id, nebula_context_snapshot_field(payload, 'owner_type'), "
    "nebula_context_snapshot_field(payload, 'owner_id'), "
    "(coalesce(nebula_context_snapshot_version(nebula_context_snapshot_field(payload, 'version')), 1)), "
    'created_at, id COLLATE "C") '
    "WHERE kind = 'context_snapshots'"
)
SQLITE = (
    f"CREATE INDEX IF NOT EXISTS {INDEX} ON entities "
    "(engagement_id, json_extract(payload, '$.owner_type'), "
    "json_extract(payload, '$.owner_id'), "
    "coalesce(CAST(json_extract(payload, '$.version') AS BIGINT), 1), "
    "created_at, id) WHERE kind = 'context_snapshots'"
)
# A literal escaped NUL can be stored in PostgreSQL json, even in a field
# unrelated to the indexed keys. Retry extraction on a normalized copy to
# keep old snapshots indexable without rewriting their saved memory.
FIELD_FUNCTION = r"""
CREATE OR REPLACE FUNCTION nebula_context_snapshot_field(document json, field text)
RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $$
BEGIN
    RETURN json_extract_path_text(document, field);
EXCEPTION WHEN untranslatable_character THEN
    RETURN json_extract_path_text(
        replace(document::text, E'\\u0000', E'\\ufffd')::json, field
    );
END
$$
"""
VERSION_FUNCTION = """
CREATE OR REPLACE FUNCTION nebula_context_snapshot_version(value text)
RETURNS numeric LANGUAGE plpgsql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $$
BEGIN
    RETURN value::numeric;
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
        op.execute(SQLITE)
        return
    op.execute(FIELD_FUNCTION)
    op.execute(VERSION_FUNCTION)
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
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION nebula_context_snapshot_version(text)")
        op.execute("DROP FUNCTION nebula_context_snapshot_field(json, text)")
