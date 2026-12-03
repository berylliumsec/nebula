"""Remove redundant replay indexes and narrow sparse PostgreSQL lookups."""

from collections.abc import Callable

from alembic import op
import sqlalchemy as sa

revision = "0064_trim_redundant_indexes"
down_revision = "0063_context_snapshot_latest"
branch_labels = None
depends_on = None

REPLAY_INDEXES = (
    ("ix_run_events_replay", "run_events", ("run_id", "sequence")),
    ("ix_operation_events_replay", "operation_events", ("operation_id", "sequence")),
    ("ix_chat_turn_steps_replay", "chat_turn_step_events", ("turn_id", "sequence")),
    (
        "ix_chat_turn_checkpoints_latest",
        "chat_turn_checkpoints",
        ("turn_id", "through_step"),
    ),
)
SPARSE_ENTITY_INDEXES = (
    (
        "ix_entities_artifact_tool_call_created",
        "ix_entities_linked_artifact_created",
        ("kind", "engagement_id", "artifact_tool_call_id", "created_at", "id"),
        "artifact_tool_call_id",
    ),
    (
        "ix_entities_tool_call_turn_status_created",
        "ix_entities_linked_harness_call_created",
        (
            "kind",
            "tool_call_harness_turn_id",
            "engagement_id",
            "tool_call_status",
            "created_at",
            "id",
        ),
        "tool_call_harness_turn_id",
    ),
)
INVALID_INDEX = sa.text(
    "SELECT NOT i.indisvalid FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name AND c.relnamespace = current_schema()::regnamespace"
)


def _populated(connection: sa.Connection) -> bool:
    tables = ("entities", *(table for _, table, _ in REPLAY_INDEXES))
    checks = " OR ".join(f"EXISTS (SELECT 1 FROM {table})" for table in tables)
    return bool(connection.scalar(sa.text(f"SELECT {checks}")))


def _postgresql_change(change: Callable[[sa.Connection, str], None]) -> None:
    connection = op.get_bind()
    if not _populated(connection):
        # An empty bootstrap or copy target belongs to its caller's transaction.
        change(connection, "")
        return
    context = op.get_context()
    if getattr(context, "_transaction", None) is not None:
        with context.autocommit_block():
            change(connection, "CONCURRENTLY ")
        return
    # Core bootstrap gives Alembic an already-open transaction.
    connection.commit()
    previous = connection.get_isolation_level()
    connection.execution_options(isolation_level="AUTOCOMMIT")
    try:
        change(connection, "CONCURRENTLY ")
    finally:
        connection.execution_options(isolation_level=previous)
        connection.begin()


def _create(
    connection: sa.Connection,
    mode: str,
    name: str,
    table: str,
    columns: tuple[str, ...],
    where: str = "",
) -> None:
    if connection.scalar(INVALID_INDEX, {"name": name}):
        # An interrupted concurrent build can leave an unusable index behind.
        connection.exec_driver_sql(f"DROP INDEX {mode}IF EXISTS {name}")
    connection.exec_driver_sql(
        f"CREATE INDEX {mode}IF NOT EXISTS {name} ON {table} ({', '.join(columns)}){where}"
    )


def _upgrade_postgresql(connection: sa.Connection, mode: str) -> None:
    for full_name, partial_name, columns, lookup_key in SPARSE_ENTITY_INDEXES:
        _create(
            connection,
            mode,
            partial_name,
            "entities",
            columns,
            f" WHERE {lookup_key} IS NOT NULL",
        )
        connection.exec_driver_sql(f"DROP INDEX {mode}IF EXISTS {full_name}")
    # Each drop leaves the unique-constraint index available to every release.
    for name, _, _ in REPLAY_INDEXES:
        connection.exec_driver_sql(f"DROP INDEX {mode}IF EXISTS {name}")


def _downgrade_postgresql(connection: sa.Connection, mode: str) -> None:
    for full_name, partial_name, columns, _ in SPARSE_ENTITY_INDEXES:
        _create(connection, mode, full_name, "entities", columns)
        connection.exec_driver_sql(f"DROP INDEX {mode}IF EXISTS {partial_name}")
    for name, table, columns in REPLAY_INDEXES:
        _create(connection, mode, name, table, columns)


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        _postgresql_change(_upgrade_postgresql)
        return
    for name, table, _ in REPLAY_INDEXES:
        op.drop_index(name, table_name=table)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        _postgresql_change(_downgrade_postgresql)
        return
    for name, table, columns in REPLAY_INDEXES:
        op.create_index(name, table, list(columns))
