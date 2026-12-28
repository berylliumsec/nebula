"""Stable SQL shapes for the filtered lookup indexes on entities."""

from typing import Any
from sqlalchemy import Boolean, String, and_, func, literal
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


def visible_harness_chat_title(row, dialect: str):
    # Literal paths are intentional: PostgreSQL prepared plans and SQLite's
    # partial-index matcher must be able to prove the index predicate.
    values = []
    value: Any
    for key in ("temporary_assistant", "side_chat"):
        if dialect == "sqlite":
            value = func.json_extract(
                row.payload, literal("$.metadata." + key, literal_execute=True)
            )
        else:
            value = func.json_extract_path_text(
                row.payload,
                literal("metadata", literal_execute=True),
                literal(key, literal_execute=True),
            ).cast(Boolean)
        values.append(
            func.coalesce(value, literal(False, literal_execute=True)).is_(False)
        )
    return and_(row.kind == literal("chat_sessions", literal_execute=True), *values)


# Storage rows that still need work: a dispatch the loop has not sent, an open
# incident, an action without a final outcome. Settled rows are kept as
# history, so these reads must not page through it (see the partial indexes
# in 0051_storage_open_rows). Each entry is (field, values, values-are-open).
STORAGE_OPEN_ROWS: dict[str, tuple[str, tuple[str, ...], bool]] = {
    "storage_dispatches": ("status", ("pending",), True),
    "storage_incidents": ("state", ("resolved",), False),
    "storage_actions": ("status", ("expired", "complete", "failed"), False),
}

# Claims that name live work: a running goal, a harness turn or session that is
# still active, a running subagent, a Mission run that is not settled. Restart
# recovery and the state auditor read these by status, and settled history
# grows without bound, so each kind has a partial index over only these rows
# (0057_open_claim_rows). The database maintains it from the payload on every
# write, so no writer needs to keep a projection in sync. 0067_open_project_jobs
# adds the documents still being indexed and the exports still being built.
OPEN_CLAIM_ROWS: dict[str, tuple[str, ...]] = {
    "chat_goals": ("running",),
    "harness_turns": ("queued", "running", "waiting_approval"),
    "harness_sessions": ("starting", "running", "waiting_approval"),
    "chat_subagents": ("running",),
    "runs": ("queued", "planning", "running", "waiting_approval", "cancelling"),
    "knowledge": ("indexing",),
    "engagement_exports": ("queued", "exporting"),
}


def open_claim_row(row, kind: str, dialect: str):
    """A row of ``kind`` whose status is an open claim, as its index states it."""
    values = OPEN_CLAIM_ROWS[kind]
    value = storage_payload_text(row, "status", dialect)
    literals = [literal(item, literal_execute=True) for item in values]
    test = value == literals[0] if len(literals) == 1 else value.in_(literals)
    return and_(row.kind == literal(kind, literal_execute=True), test)


def storage_payload_text(row, key: str, dialect: str):
    """A top-level payload string in the exact form the storage indexes use."""
    if dialect == "sqlite":
        return func.json_extract(row.payload, literal("$." + key, literal_execute=True))
    return func.json_extract_path_text(row.payload, literal(key, literal_execute=True))


def open_storage_row(row, kind: str, dialect: str):
    # Literal values, as above, so both planners can match the partial index.
    field, values, open_values = STORAGE_OPEN_ROWS[kind]
    value = storage_payload_text(row, field, dialect)
    literals = [literal(item, literal_execute=True) for item in values]
    if len(literals) == 1:
        test = value == literals[0] if open_values else value != literals[0]
    else:
        test = value.in_(literals) if open_values else value.not_in(literals)
    return and_(row.kind == literal(kind, literal_execute=True), test)


# Tool calls of one chat turn, across projects: restart and stalled-wait
# recovery read them by ``chat_turn_id`` (see 0056_tool_call_chat_turn_lookup).
TOOL_CALL_CHAT_TURN_KEY = "chat_turn_id"


class payload_key_text(FunctionElement):
    """A top-level payload string with its key rendered as a literal.

    ``payload[key].as_string()`` binds the key as a parameter, which a
    prepared plan cannot match to an expression index. This renders the
    expression the lookup indexes use on each dialect. The key travels as
    literal-execute parameters, so a cached statement never reuses another
    key.
    """

    type = String()
    inherit_cache = True
    name = "payload_key_text"

    def __init__(self, column: Any, key: str) -> None:
        super().__init__(
            column,
            literal(key, literal_execute=True),
            literal("$." + key, literal_execute=True),
        )


@compiles(payload_key_text, "postgresql")
def _payload_key_text_postgresql(element, compiler, **kw):
    column, key, _path = element.clauses.clauses
    return "json_extract_path_text(%s, %s)" % (
        compiler.process(column, **kw),
        compiler.process(key, **kw),
    )


@compiles(payload_key_text)
def _payload_key_text_default(element, compiler, **kw):
    column, _key, path = element.clauses.clauses
    return "json_extract(%s, %s)" % (
        compiler.process(column, **kw),
        compiler.process(path, **kw),
    )


def tool_call_chat_turn(row, turn_id: Any):
    """Tool calls of one chat turn, in the exact form the partial index uses."""

    return and_(
        row.kind == literal("tool_calls", literal_execute=True),
        payload_key_text(row.payload, TOOL_CALL_CHAT_TURN_KEY) == turn_id,
    )


# Updates of one work item, or written by one chat, newest first (see
# 0068_work_update_lookups).
WORK_UPDATE_KEYS = frozenset({"item_id", "source_session_id"})


def work_update_lookup(row, key: str, value: Any):
    """Work updates whose ``key`` is ``value``, as their partial index states it."""

    return and_(
        row.kind == literal("work_updates", literal_execute=True),
        payload_key_text(row.payload, key) == value,
    )


def payload_lookup(row, kind: str, key: str, values: Any):
    """Records of ``kind`` whose ``key`` is in ``values``.

    The form the partial indexes of 0069_chat_delete_lookups state.
    """

    return and_(
        row.kind == literal(kind, literal_execute=True),
        payload_key_text(row.payload, key).in_(values),
    )
