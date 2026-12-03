"""Index saved follow-up queues that can still need dispatch or reconciliation.

The predicate depends only on the existing JSON. PostgreSQL maintains the
index for historical records and writes by older workers as well.
"""

from alembic import op
import sqlalchemy as sa

revision = "0062_actionable_chat_queues"
down_revision = "0061_work_observation_revisions"
branch_labels = None
depends_on = None

INDEX = "ix_entities_chat_queues_actionable"
CREATE_FUNCTION = r"""
CREATE OR REPLACE FUNCTION nebula_chat_queue_has_work(queue_payload json)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
    -- PostgreSQL json can store escapes its extraction operators reject.
    -- Pass these uncommon rows to the existing queue decoder.
    SELECT CASE
        WHEN queue_payload::text ~ $re$\\u(0000|[dD][89a-fA-F][0-9a-fA-F]{2})$re$
        THEN true
        ELSE (
            SELECT coalesce(bool_or(
                item.value ->> 'status' IN ('claiming', 'sending')
                OR (item.value ->> 'status' = 'needs_review'
                    AND item.value ->> 'turn_id' IS NOT NULL)
            ), false)
            OR (
                queue_payload ->> 'paused' IS DISTINCT FROM 'true'
                AND coalesce(
                    (array_agg(item.value ->> 'status' ORDER BY item.position)
                        FILTER (WHERE item.value ->> 'status' IN ('queued', 'needs_review')))[1]
                    = 'queued', false
                )
            )
            FROM json_array_elements(
                CASE WHEN json_typeof(queue_payload -> 'items') = 'array'
                     THEN queue_payload -> 'items' ELSE '[]'::json END
            ) WITH ORDINALITY AS item(value, position)
        )
    END
$$
"""
CREATE_INDEX = (
    "CREATE INDEX {concurrently}IF NOT EXISTS "
    + INDEX
    + " ON entities (engagement_id, id) INCLUDE (revision)"
    " WHERE kind = 'chat_queues' AND nebula_chat_queue_has_work(payload)"
)
INVALID = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i"
    " JOIN pg_class c ON c.oid = i.indexrelid"
    " WHERE c.relname = :name AND c.relnamespace = current_schema()::regnamespace"
)


def _build_concurrently(connection: sa.Connection) -> None:
    if connection.scalar(INVALID, {"name": INDEX}):
        connection.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    connection.exec_driver_sql(CREATE_INDEX.format(concurrently="CONCURRENTLY "))


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    op.execute(CREATE_FUNCTION)
    if connection.scalar(sa.text("SELECT NOT EXISTS (SELECT 1 FROM entities)")):
        op.execute(CREATE_INDEX.format(concurrently=""))
        return

    context = op.get_context()
    if getattr(context, "_transaction", None) is not None:
        with context.autocommit_block():
            _build_concurrently(connection)
        return
    # Core bootstrap supplies the outer transaction.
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
        op.execute("DROP FUNCTION nebula_chat_queue_has_work(json)")
