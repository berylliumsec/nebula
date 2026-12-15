"""Structured views over saved tool output, queried by tool_output.search.

A view reads one artifact as records (JSON nodes, disassembly functions and
instructions, symbols) so an agent can ask for exactly what it needs instead
of paging through text. Views are detected from the artifact's own bytes, and
each view's index is built on first query into a SQLite file cached under the
artifact store, keyed by the artifact's content digest. Artifacts are
immutable, so a cached index never goes stale; it is derived data that can be
deleted and rebuilt at any time.

See docs/design/tool-aware-output-search.md.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, BinaryIO, Literal, Protocol

VIEW_BUILD_SECONDS = 30.0
_BUILD_CHECK_EVERY = 4096
_MAX_LINE_BYTES = 64 * 1024
_IN_VALUES = 100

FieldKind = Literal["text", "address", "int", "bool"]
Operator = Literal["eq", "in", "prefix", "contains", "range", "covers"]
OPERATORS: tuple[str, ...] = ("eq", "in", "prefix", "contains", "range", "covers")


class ViewQueryError(ValueError):
    """A view query the agent can correct; the message says how."""


class ViewBuildTimeout(ViewQueryError):
    pass


@dataclass(frozen=True)
class FieldSpec:
    column: str
    kind: FieldKind
    ops: tuple[str, ...]
    description: str = ""


@dataclass(frozen=True)
class RecordSpec:
    """One record kind of a view: its table, filterable fields and rendering."""

    kind: str
    table: str
    fields: dict[str, FieldSpec]
    render: Callable[[sqlite3.Row], dict[str, Any]]
    match_text: Callable[[sqlite3.Row], Sequence[str]]


class OutputView(Protocol):
    name: str
    version: int
    summary: str
    records: dict[str, RecordSpec]

    def sniff(self, head: str, *, media_type: str) -> bool: ...

    def build(
        self, stream: BinaryIO, db: sqlite3.Connection, *, deadline: float
    ) -> None: ...

    def record_kind(self, predicates: list[Any]) -> str: ...


# ---------------------------------------------------------------- helpers


def address_key(value: Any) -> str:
    """A 16-digit lowercase hex key; text order equals numeric order."""

    if isinstance(value, bool):
        raise ViewQueryError("an address must be a number or a hex string")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip().lower()
        text = text[2:] if text.startswith("0x") else text
        if not text or len(text) > 16 or any(c not in "0123456789abcdef" for c in text):
            raise ViewQueryError(
                f'{value!r} is not an address; use a hex string such as "0x100003f40"'
            )
        number = int(text, 16)
    else:
        raise ViewQueryError("an address must be a number or a hex string")
    if not 0 <= number < 1 << 64:
        raise ViewQueryError("an address must fit in 64 bits")
    return f"{number:016x}"


def address_text(key: str | None) -> str | None:
    if key is None:
        return None
    return "0x" + (key.lstrip("0") or "0")


def iter_text_lines(
    stream: BinaryIO, *, deadline: float | None = None
) -> Iterator[tuple[int, str]]:
    """Physical lines (1-based), each capped at 64 KiB, decoded leniently."""

    line_no = 0
    while True:
        raw = stream.readline(_MAX_LINE_BYTES + 1)
        if not raw:
            return
        line_no += 1
        if len(raw) > _MAX_LINE_BYTES and not raw.endswith(b"\n"):
            while True:
                rest = stream.readline(_MAX_LINE_BYTES + 1)
                if not rest or rest.endswith(b"\n"):
                    break
        if deadline is not None and line_no % _BUILD_CHECK_EVERY == 0:
            check_deadline(deadline)
        yield (
            line_no,
            raw[:_MAX_LINE_BYTES].decode("utf-8", errors="replace").rstrip("\r\n"),
        )


def check_deadline(deadline: float) -> None:
    if monotonic() > deadline:
        raise ViewBuildTimeout(
            "building this view took longer than its budget; use tool_output.search "
            "without view, or narrow the command that produced the output"
        )


def head_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- registry


def _registry() -> dict[str, OutputView]:
    from .disassembly import DISASSEMBLY
    from .json_view import JSON_VIEW
    from .symbols import SYMBOLS

    return {view.name: view for view in (JSON_VIEW, DISASSEMBLY, SYMBOLS)}


_VIEWS: dict[str, OutputView] | None = None


def views() -> dict[str, OutputView]:
    global _VIEWS
    if _VIEWS is None:
        _VIEWS = _registry()
    return _VIEWS


def view_named(name: str) -> OutputView:
    found = views().get(name)
    if found is None:
        raise ViewQueryError(
            f"unknown view {name!r}; available views: {', '.join(sorted(views()))}"
        )
    return found


def sniff_views(head: bytes, *, media_type: str) -> list[str]:
    """Views this artifact supports, judged from its first bytes."""

    text = head_text(head)
    return [
        name
        for name, view in views().items()
        if view.sniff(text, media_type=media_type)
    ]


def describe_view(view: OutputView) -> dict[str, Any]:
    return {
        "view": view.name,
        "summary": view.summary,
        "records": {
            kind: {
                name: {
                    "ops": list(spec.ops),
                    **({"about": spec.description} if spec.description else {}),
                }
                for name, spec in record.fields.items()
            }
            for kind, record in view.records.items()
        },
    }


def tool_description_summary() -> str:
    """One sentence per view for the tool description."""

    parts = []
    for view in views().values():
        fields = sorted(
            {name for record in view.records.values() for name in record.fields}
        )
        parts.append(f"{view.name} ({view.summary}; fields: {', '.join(fields)})")
    return "; ".join(parts)


# ---------------------------------------------------------------- index cache


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
            if len(_locks) > 1024:
                for stale in list(_locks)[:512]:
                    if stale != key and not _locks[stale].locked():
                        _locks.pop(stale, None)
        return lock


@dataclass
class OpenedIndex:
    db: sqlite3.Connection
    built_ms: int | None = None


def open_index(
    cache_root: Path,
    *,
    sha256: str,
    view: OutputView,
    open_stream: Callable[[], BinaryIO],
    build_seconds: float = VIEW_BUILD_SECONDS,
) -> OpenedIndex:
    """Open (building if needed) this content's index for ``view``."""

    cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = cache_root / f"{sha256}.{view.name}.v{view.version}.sqlite"
    built_ms: int | None = None
    if not path.exists():
        with _lock_for(path.name):
            if not path.exists():
                started = monotonic()
                temporary = path.with_name(
                    f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                temporary.unlink(missing_ok=True)
                try:
                    db = sqlite3.connect(temporary)
                    try:
                        db.execute("PRAGMA journal_mode=OFF")
                        db.execute("PRAGMA synchronous=OFF")
                        with open_stream() as stream:
                            view.build(stream, db, deadline=started + build_seconds)
                        db.commit()
                    finally:
                        db.close()
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
                built_ms = int((monotonic() - started) * 1000)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return OpenedIndex(db=db, built_ms=built_ms)


# ---------------------------------------------------------------- queries


@dataclass
class Predicate:
    field: str
    op: str
    value: Any


@dataclass
class CompiledQuery:
    kind: str
    sql: str
    params: list[Any] = field(default_factory=list)


def parse_where(where: Any) -> list[Predicate]:
    if where is None:
        return []
    if not isinstance(where, list):
        raise ViewQueryError("where must be a list of {field, op, value} objects")
    if len(where) > 16:
        raise ViewQueryError("where accepts at most 16 predicates")
    predicates = []
    for item in where:
        if not isinstance(item, dict) or set(item) - {"field", "op", "value"}:
            raise ViewQueryError("each where item must be {field, op, value}")
        field_name, op = item.get("field"), item.get("op", "eq")
        if not isinstance(field_name, str) or not field_name:
            raise ViewQueryError("each where item needs a field name")
        if op not in OPERATORS:
            raise ViewQueryError(f"op must be one of {', '.join(OPERATORS)}")
        if "value" not in item:
            raise ViewQueryError(f"where item for {field_name!r} needs a value")
        predicates.append(Predicate(field_name, op, item["value"]))
    return predicates


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalise(spec: FieldSpec, name: str, value: Any) -> Any:
    if spec.kind == "address":
        return address_key(value)
    if spec.kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ViewQueryError(f"{name} takes an integer")
        return value
    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise ViewQueryError(f"{name} takes true or false")
        return int(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str):
        raise ViewQueryError(f"{name} takes a string")
    return value


def compile_query(
    view: OutputView, predicates: list[Predicate], *, after_row: int
) -> CompiledQuery:
    kinds = [p.value for p in predicates if p.field == "kind"]
    if kinds:
        kind = kinds[0]
        if kind not in view.records or any(
            p.op != "eq" for p in predicates if p.field == "kind"
        ):
            raise ViewQueryError(f"kind must be eq one of: {', '.join(view.records)}")
    else:
        kind = view.record_kind(predicates)
    record = view.records[kind]
    clauses = ["id > ?"]
    params: list[Any] = [after_row]
    for predicate in predicates:
        if predicate.field == "kind":
            continue
        spec = record.fields.get(predicate.field)
        if spec is None:
            raise ViewQueryError(
                f"{view.name} {kind} records have no field {predicate.field!r}; "
                f"fields: {', '.join(sorted(record.fields))}"
                + (
                    f"; other record kinds: {', '.join(k for k in view.records if k != kind)} "
                    '(select one with {"field": "kind", "op": "eq", "value": …})'
                    if len(view.records) > 1
                    else ""
                )
            )
        if predicate.op not in spec.ops:
            raise ViewQueryError(
                f"{predicate.field} supports ops: {', '.join(spec.ops)}"
            )
        column = spec.column
        if predicate.op != "covers" and ":" in column:
            column = column.split(":", 1)[0]
        if predicate.op == "eq":
            clauses.append(f"{column} = ?")
            params.append(_normalise(spec, predicate.field, predicate.value))
        elif predicate.op == "in":
            values = predicate.value
            if not isinstance(values, list) or not values or len(values) > _IN_VALUES:
                raise ViewQueryError(f"in takes a list of 1-{_IN_VALUES} values")
            clauses.append(f"{column} IN ({', '.join('?' for _ in values)})")
            params.extend(_normalise(spec, predicate.field, item) for item in values)
        elif predicate.op in {"prefix", "contains"}:
            text = _normalise(spec, predicate.field, predicate.value)
            pattern = (
                _like(text) + "%"
                if predicate.op == "prefix"
                else "%" + _like(text) + "%"
            )
            clauses.append(f"{column} LIKE ? ESCAPE '\\'")
            params.append(pattern)
        elif predicate.op == "range":
            bounds = predicate.value
            if not isinstance(bounds, list) or len(bounds) != 2:
                raise ViewQueryError("range takes [low, high] (inclusive)")
            clauses.append(f"{column} BETWEEN ? AND ?")
            params.extend(_normalise(spec, predicate.field, item) for item in bounds)
        elif predicate.op == "covers":
            start, end = column.split(":", 1)
            clauses.append(f"{start} <= ? AND {end} > ?")
            key = _normalise(spec, predicate.field, predicate.value)
            params.extend([key, key])
    return CompiledQuery(
        kind=kind,
        sql=f"SELECT * FROM {record.table} WHERE {' AND '.join(clauses)} ORDER BY id",
        params=params,
    )


def encode_view_cursor(view: str, artifact_id: str, row: int) -> str:
    payload = json.dumps({"w": view, "a": artifact_id, "r": row}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_view_cursor(cursor: str) -> dict[str, Any] | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw)
    except (
        ValueError,
        TypeError,
    ):  # diagnostic-expected: an unreadable cursor is reported by the caller
        return None
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("w"), str)
        and isinstance(payload.get("a"), str)
        and isinstance(payload.get("r"), int)
        and not isinstance(payload.get("r"), bool)
        and payload["r"] >= 0
    ):
        return payload
    return None


__all__ = [
    "FieldSpec",
    "OpenedIndex",
    "OutputView",
    "Predicate",
    "RecordSpec",
    "VIEW_BUILD_SECONDS",
    "ViewBuildTimeout",
    "ViewQueryError",
    "address_key",
    "address_text",
    "compile_query",
    "decode_view_cursor",
    "describe_view",
    "encode_view_cursor",
    "iter_text_lines",
    "open_index",
    "parse_where",
    "sniff_views",
    "tool_description_summary",
    "view_named",
    "views",
]
