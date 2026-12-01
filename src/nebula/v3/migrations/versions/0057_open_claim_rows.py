"""Index the claims that still name live work, not their settled history.

Restart recovery and the state auditor read running goals, active harness
turns and sessions, running subagents and unsettled Mission runs by status.
Settled rows of those kinds grow without bound, and with only the kind index
each read parsed every row's payload.

Index-only and additive: no column or payload change, so older code keeps
reading and writing the same rows and the database maintains the indexes for
every writer; existing rows are indexed when each index is built. PostgreSQL
builds them concurrently, so writers are not blocked while they build; an
invalid index left by an interrupted build is replaced.
"""

from alembic import op
import sqlalchemy as sa

revision = "0057_open_claim_rows"
down_revision = "0056_tool_call_chat_turn_lookup"
branch_labels = None
depends_on = None

# (kind, open statuses): the exact predicates query_predicates.open_claim_row
# renders.
CLAIMS = (
    ("chat_goals", ("running",)),
    ("harness_turns", ("queued", "running", "waiting_approval")),
    ("harness_sessions", ("starting", "running", "waiting_approval")),
    ("chat_subagents", ("running",)),
    ("runs", ("queued", "planning", "running", "waiting_approval", "cancelling")),
)
INVALID = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name "
    "AND c.relnamespace = current_schema()::regnamespace"
)


def _name(kind: str) -> str:
    return "ix_entities_" + kind + "_open"


def _statement(kind: str, values: tuple[str, ...], dialect: str, prefix: str) -> str:
    value = (
        "json_extract(payload, '$.status')"
        if dialect == "sqlite"
        else "json_extract_path_text(payload, 'status')"
    )
    quoted = ", ".join("'" + item + "'" for item in values)
    test = f"{value} = {quoted}" if len(values) == 1 else f"{value} IN ({quoted})"
    return (
        f"CREATE INDEX {prefix}IF NOT EXISTS {_name(kind)} ON entities "
        f"(kind, created_at, id) WHERE kind = '{kind}' AND {test}"
    )


def _build_concurrently(connection: sa.Connection) -> None:
    for kind, values in CLAIMS:
        if connection.scalar(INVALID, {"name": _name(kind)}):
            connection.exec_driver_sql(
                f"DROP INDEX CONCURRENTLY IF EXISTS {_name(kind)}"
            )
        connection.exec_driver_sql(
            _statement(kind, values, "postgresql", "CONCURRENTLY ")
        )


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        for kind, values in CLAIMS:
            op.execute(_statement(kind, values, "sqlite", ""))
        return
    if connection.scalar(sa.text("SELECT NOT EXISTS (SELECT 1 FROM entities)")):
        # A new or copy-target schema: nothing to scan, and the build stays
        # inside the caller's all-or-nothing transaction.
        for kind, values in CLAIMS:
            op.execute(_statement(kind, values, "postgresql", ""))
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
    for kind, _values in reversed(CLAIMS):
        op.drop_index(_name(kind), table_name="entities")
