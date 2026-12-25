"""Keep NUL characters out of every row Core writes.

PostgreSQL refuses NUL in a text column, and stores ``\\u0000`` in JSON but then
fails any query that reads a field of that value, so one record could break
reads of its whole kind. SQLite accepts both. Tool output, imported files and
pasted text can all contain NUL, so it is replaced with U+FFFD, the visible
replacement character, where values reach the database. ``Database`` installs
this on both dialects, which makes them store the same thing.
"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine

REPLACEMENT = "\ufffd"
# An odd run of backslashes ends in the escape itself; "\\\\u0000" is the
# ordinary text of a backslash followed by "u0000".
_ESCAPED_NUL = re.compile(r"(?<!\\)((?:\\\\)*)\\u0000")


def dump_json(value: Any) -> str:
    """``json.dumps`` for JSON columns, without NUL characters."""

    text = json.dumps(value)
    if "\\u0000" in text:
        text = _ESCAPED_NUL.sub(r"\1\\ufffd", text)
    return text


def stored_payload_equals(stored: Any, sent: Any) -> bool:
    """Whether a stored JSON payload is what writing ``sent`` stores."""

    return stored == sent or stored == json.loads(dump_json(sent))


def _clean(values: Any) -> Any:
    items = values.items() if isinstance(values, dict) else enumerate(values)
    changes = {
        key: value.replace("\x00", REPLACEMENT)
        for key, value in items
        if isinstance(value, str) and "\x00" in value
    }
    if not changes:
        return values
    if isinstance(values, dict):
        return {**values, **changes}
    return tuple(changes.get(index, value) for index, value in enumerate(values))


def _clean_parameters(
    _connection: Any,
    _cursor: Any,
    statement: str,
    parameters: Any,
    _context: Any,
    executemany: bool,
) -> tuple[str, Any]:
    if not parameters:
        return statement, parameters
    # SQLAlchemy also sets ``executemany`` when it folds many rows into one
    # INSERT, and then sends one set of parameters rather than a list of sets.
    if (
        executemany
        and isinstance(parameters, (list, tuple))
        and isinstance(parameters[0], (dict, list, tuple))
    ):
        return statement, [_clean(values) for values in parameters]
    return statement, _clean(parameters)


def install_nul_replacement(engine: Engine) -> None:
    """Replace NUL in the text parameters of every statement on ``engine``."""

    event.listen(engine, "before_cursor_execute", _clean_parameters, retval=True)


__all__ = ["dump_json", "install_nul_replacement", "stored_payload_equals"]
