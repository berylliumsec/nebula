"""Maintain the open terminal recovery set as operation events are appended."""

from alembic import op
import sqlalchemy as sa

revision = "0065_open_container_terminals"
down_revision = "0064_trim_redundant_indexes"
branch_labels = None
depends_on = None


INDEX = "ix_operation_events_container_terminal_history"
SPARSE_HISTORY = "operation_kind = 'container_terminal' OR event_type = 'container_terminal.terminal'"
POSTGRESQL_INDEX = f"""
    CREATE INDEX {{concurrently}}IF NOT EXISTS {INDEX} ON operation_events
        (operation_id, sequence DESC) INCLUDE (id, engagement_id, operation_kind, event_type)
    WHERE {SPARSE_HISTORY}
"""
INVALID = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name AND c.relnamespace = current_schema()::regnamespace"
)
BACKFILL_SELECT = f"""
    SELECT head.operation_id, head.engagement_id, head.id, head.sequence
    FROM (
        SELECT operation_id, engagement_id, id, sequence, operation_kind,
               ROW_NUMBER() OVER (PARTITION BY operation_id ORDER BY sequence DESC) AS position,
               MAX(CASE WHEN event_type = 'container_terminal.terminal' THEN 1 ELSE 0 END)
                   OVER (PARTITION BY operation_id) AS settled
        FROM operation_events
        WHERE {SPARSE_HISTORY}
    ) AS head
    WHERE head.position = 1 AND head.settled = 0 AND head.operation_kind = 'container_terminal'
"""


_UPSERT_HEAD = """
    INSERT INTO open_container_terminals (operation_id, engagement_id, event_id, sequence)
    SELECT NEW.operation_id, NEW.engagement_id, NEW.id, NEW.sequence
    WHERE EXISTS (
        SELECT 1 FROM open_container_terminals WHERE operation_id = NEW.operation_id
    ) OR NOT EXISTS (
        SELECT 1 FROM operation_events
        WHERE operation_id = NEW.operation_id AND event_type = 'container_terminal.terminal'
    )
    ON CONFLICT (operation_id) DO UPDATE SET
        engagement_id = excluded.engagement_id,
        event_id = excluded.event_id,
        sequence = excluded.sequence
    WHERE open_container_terminals.sequence < excluded.sequence
"""


def _create_sparse_index(connection: sa.Connection) -> None:
    if connection.scalar(INVALID, {"name": INDEX}):
        connection.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    connection.exec_driver_sql(POSTGRESQL_INDEX.format(concurrently="CONCURRENTLY "))


def _prepare_sparse_history(connection: sa.Connection) -> None:
    if connection.scalar(sa.text("SELECT NOT EXISTS (SELECT 1 FROM operation_events)")):
        # A new or copy-target schema can stay in its caller's transaction.
        op.execute(POSTGRESQL_INDEX.format(concurrently=""))
        return
    # Build before taking the trigger's write-conflicting lock. Keep the
    # revision unapplied until the subsequent trigger and backfill commit.
    context = op.get_context()
    if getattr(context, "_transaction", None) is not None:
        with context.autocommit_block():
            _create_sparse_index(connection)
        return
    connection.commit()
    previous = connection.get_isolation_level()
    connection.execution_options(isolation_level="AUTOCOMMIT")
    try:
        _create_sparse_index(connection)
    finally:
        connection.execution_options(isolation_level=previous)
        connection.begin()


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        _prepare_sparse_history(op.get_bind())
    op.create_table(
        "open_container_terminals",
        sa.Column("operation_id", sa.String(200), primary_key=True),
        sa.Column("engagement_id", sa.String(200), nullable=False),
        sa.Column(
            "event_id",
            sa.String(200),
            sa.ForeignKey("operation_events.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_open_container_terminals_engagement_id",
        "open_container_terminals",
        ["engagement_id"],
    )
    # Install before backfill in the same transaction. PostgreSQL's trigger
    # DDL serializes with concurrent event inserts, and SQLite has one writer.
    # Retained versions already append these events under the operation lock.
    if postgres:
        op.execute(f"""
            CREATE FUNCTION nebula_track_open_container_terminal() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.event_type = 'container_terminal.terminal' THEN
                    DELETE FROM open_container_terminals WHERE operation_id = NEW.operation_id;
                ELSE
                    {_UPSERT_HEAD};
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        op.execute("""
            CREATE TRIGGER trg_open_container_terminal
            AFTER INSERT ON operation_events FOR EACH ROW
            WHEN (
                NEW.operation_kind = 'container_terminal' OR
                NEW.event_type = 'container_terminal.terminal'
            )
            EXECUTE FUNCTION nebula_track_open_container_terminal()
        """)
    else:
        op.execute(f"""
            CREATE TRIGGER trg_open_container_terminal
            AFTER INSERT ON operation_events
            WHEN NEW.operation_kind = 'container_terminal'
                 AND NEW.event_type <> 'container_terminal.terminal'
            BEGIN
                {_UPSERT_HEAD};
            END
        """)
        op.execute("""
            CREATE TRIGGER trg_settled_container_terminal
            AFTER INSERT ON operation_events
            WHEN NEW.event_type = 'container_terminal.terminal'
            BEGIN
                DELETE FROM open_container_terminals WHERE operation_id = NEW.operation_id;
            END
        """)
    op.execute(f"""
        INSERT INTO open_container_terminals (operation_id, engagement_id, event_id, sequence)
        {BACKFILL_SELECT}
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER trg_open_container_terminal ON operation_events")
        op.execute("DROP FUNCTION nebula_track_open_container_terminal()")
        op.drop_index(INDEX, table_name="operation_events")
    else:
        op.execute("DROP TRIGGER trg_open_container_terminal")
        op.execute("DROP TRIGGER trg_settled_container_terminal")
    op.drop_table("open_container_terminals")
