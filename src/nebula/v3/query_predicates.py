"""Stable SQL shapes for the filtered lookup indexes on entities."""

from typing import Any
from sqlalchemy import JSON, Boolean, String, and_, case, func, literal, or_, select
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
# write, so no writer needs to keep a projection in sync.
OPEN_CLAIM_ROWS: dict[str, tuple[str, ...]] = {
    "chat_goals": ("running",),
    "harness_turns": ("queued", "running", "waiting_approval"),
    "harness_sessions": ("starting", "running", "waiting_approval"),
    "chat_subagents": ("running",),
    "runs": ("queued", "planning", "running", "waiting_approval", "cancelling"),
}


def open_claim_row(row, kind: str, dialect: str):
    """A row of ``kind`` whose status is an open claim, as its index states it."""
    values = OPEN_CLAIM_ROWS[kind]
    value = storage_payload_text(row, "status", dialect)
    literals = [literal(item, literal_execute=True) for item in values]
    test = value == literals[0] if len(literals) == 1 else value.in_(literals)
    return and_(row.kind == literal(kind, literal_execute=True), test)


def queue_sends_by_itself(row, dialect: str):
    """A chat queue with a follow-up its worker sends without the operator.

    One is being sent, or the first that is still open is queued in a queue
    that is not paused. A follow-up that needs review waits for the operator,
    and so does everything behind it.
    """
    if dialect == "sqlite":
        item = func.json_each(row.payload, "$.items").table_valued("key", "value")
        status, position = func.json_extract(item.c.value, "$.status"), item.c.key
        paused = func.json_extract(row.payload, "$.paused").is_(True)
    else:
        # PostgreSQL keeps escapes in json that its extraction refuses, and one
        # refused row would fail the whole admission pass. They only occur in
        # message text, so a placeholder leaves every status as it is.
        items = func.regexp_replace(
            row.payload["items"].cast(String),
            r"\\u(0000|[dD][89a-fA-F][0-9a-fA-F]{2})",
            r"\\u003f",
            "g",
        ).cast(JSON)
        item = (
            func.json_array_elements(
                case(
                    (func.json_typeof(items) == "array", items),
                    else_=func.json_build_array(),
                )
            )
            .table_valued("value", with_ordinality="position")
            .render_derived()
        )
        status = func.json_extract_path_text(item.c.value, "status")
        position = item.c.position
        paused = row.payload["paused"].cast(String) == "true"
    sending = (
        select(literal(1))
        .select_from(item)
        .where(status.in_(("claiming", "sending")))
        .correlate(row)
        .exists()
    )
    next_open = (
        select(status)
        .select_from(item)
        .where(status.in_(("queued", "needs_review")))
        .order_by(position)
        .limit(1)
        .correlate(row)
        .scalar_subquery()
    )
    sends = or_(
        sending,
        and_(
            func.coalesce(paused, False).is_(False),
            next_open == "queued",
        ),
    )
    if dialect == "sqlite":
        return and_(row.kind == "chat_queues", sends)
    # The indexed function (0062_actionable_chat_queues) finds the few queues
    # with any work; it also names those that wait for a review.
    return and_(
        row.kind == literal("chat_queues", literal_execute=True),
        func.nebula_chat_queue_has_work(row.payload),
        sends,
    )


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
