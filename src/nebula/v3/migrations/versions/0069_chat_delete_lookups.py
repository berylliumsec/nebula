"""Index the links a chat delete follows to the records it takes along.

Subagents, their messages, peer messages, goal charges and child goals name
their chat or goal only in the payload. Finding them read every record of the
kind, inside the transaction every other write of the project waits for.

Index-only and additive: no column or payload change, so older code keeps
reading and writing the same rows and the database maintains the indexes for
every writer. PostgreSQL builds them concurrently, so writers are not blocked
while they build; an invalid index left by an interrupted build is replaced.
"""

from alembic import op
import sqlalchemy as sa

revision = "0069_chat_delete_lookups"
down_revision = "0068_work_update_lookups"
branch_labels = None
depends_on = None

# (index, kind, payload key): the expressions query_predicates.payload_lookup
# renders.
INDEXES = (
    ("ix_entities_subagent_parent", "chat_subagents", "parent_session_id"),
    (
        "ix_entities_subagent_message_parent",
        "chat_subagent_messages",
        "parent_session_id",
    ),
    (
        "ix_entities_agent_message_recipient",
        "chat_agent_messages",
        "recipient_session_id",
    ),
    ("ix_entities_goal_charge_goal", "chat_goal_usage_charges", "goal_id"),
    ("ix_entities_goal_parent", "chat_goals", "parent_goal_id"),
)
INVALID = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name "
    "AND c.relnamespace = current_schema()::regnamespace"
)


def _statement(name: str, kind: str, key: str, dialect: str, prefix: str = "") -> str:
    value = (
        f"json_extract(payload, '$.{key}')"
        if dialect == "sqlite"
        else f"json_extract_path_text(payload, '{key}')"
    )
    return (
        f"CREATE INDEX {prefix}IF NOT EXISTS {name} ON entities "
        f"(({value})) WHERE kind = '{kind}'"
    )


def _build_concurrently(connection: sa.Connection) -> None:
    for name, kind, key in INDEXES:
        if connection.scalar(INVALID, {"name": name}):
            connection.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        connection.exec_driver_sql(
            _statement(name, kind, key, "postgresql", "CONCURRENTLY ")
        )


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        for name, kind, key in INDEXES:
            op.execute(_statement(name, kind, key, "sqlite"))
        return
    if connection.scalar(sa.text("SELECT NOT EXISTS (SELECT 1 FROM entities)")):
        # A new or copy-target schema: nothing to scan, and the build stays
        # inside the caller's all-or-nothing transaction.
        for name, kind, key in INDEXES:
            op.execute(_statement(name, kind, key, "postgresql"))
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
    for name, _kind, _key in reversed(INDEXES):
        op.drop_index(name, table_name="entities")
