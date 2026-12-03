"""Maintain the open terminal recovery set as operation events are appended."""

from alembic import op
import sqlalchemy as sa

revision = "0065_open_container_terminals"
down_revision = "0059_subagent_message_lookup"
branch_labels = None
depends_on = None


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


def upgrade() -> None:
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
    if op.get_bind().dialect.name == "postgresql":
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
    op.execute("""
        INSERT INTO open_container_terminals (operation_id, engagement_id, event_id, sequence)
        SELECT head.operation_id, head.engagement_id, head.id, head.sequence
        FROM (
            SELECT operation_id, engagement_id, id, sequence,
                   ROW_NUMBER() OVER (PARTITION BY operation_id ORDER BY sequence DESC) AS position
            FROM operation_events
            WHERE operation_kind = 'container_terminal'
        ) AS head
        WHERE head.position = 1 AND NOT EXISTS (
            SELECT 1 FROM operation_events AS settled
            WHERE settled.operation_id = head.operation_id
                AND settled.event_type = 'container_terminal.terminal'
        )
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER trg_open_container_terminal ON operation_events")
        op.execute("DROP FUNCTION nebula_track_open_container_terminal()")
    else:
        op.execute("DROP TRIGGER trg_open_container_terminal")
        op.execute("DROP TRIGGER trg_settled_container_terminal")
    op.drop_table("open_container_terminals")
