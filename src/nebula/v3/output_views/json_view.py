"""The json view: every node of a JSON document as a record with its path."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, BinaryIO

from ..redaction import redacted_display
from . import FieldSpec, RecordSpec, ViewQueryError, check_deadline

# json.loads holds the whole document in memory, several times its size;
# larger JSON keeps the generic search.
JSON_VIEW_MAX_BYTES = 32 * 1024 * 1024
_STORED_VALUE = 4096
_SHOWN_VALUE = 256
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _truncate(value: str, maximum: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= maximum:
        return value
    return encoded[:maximum].decode("utf-8", errors="ignore") + "…"


def format_path(parts: list[str | int]) -> str:
    text = "$"
    for part in parts:
        if isinstance(part, int):
            text += f"[{part}]"
        elif _IDENTIFIER.match(part):
            text += f".{part}"
        else:
            text += "[" + json.dumps(part, ensure_ascii=False) + "]"
    return text


_PATH_TOKEN = re.compile(
    r"""\.(?P<ident>[^.\[\]]+)|\[(?P<index>-?\d+)\]|\[(?P<quoted>"(?:[^"\\]|\\.)*")\]|\['(?P<single>(?:[^'\\]|\\.)*)'\]"""
)


def parse_path(path: str) -> list[str | int]:
    """Parse ``$.a.b[0]["odd key"]`` into its parts."""

    text = path.strip()
    if not text.startswith("$"):
        text = "$." + text if text and not text.startswith("[") else "$" + text
    position = 1
    parts: list[str | int] = []
    while position < len(text):
        match = _PATH_TOKEN.match(text, position)
        if match is None:
            raise ViewQueryError(
                f'json_path {path!r} is not valid; use the form $.key[0]["other key"]'
            )
        if match.group("ident") is not None:
            parts.append(match.group("ident"))
        elif match.group("index") is not None:
            parts.append(int(match.group("index")))
        elif match.group("quoted") is not None:
            parts.append(json.loads(match.group("quoted")))
        else:
            parts.append(match.group("single").replace("\\'", "'"))
        position = match.end()
    return parts


def load_document(stream: BinaryIO, size: int) -> Any:
    if size > JSON_VIEW_MAX_BYTES:
        raise ViewQueryError(
            f"this JSON is larger than the {JSON_VIEW_MAX_BYTES // (1024 * 1024)} MiB "
            "json view limit; use tool_output.search without view"
        )
    try:
        document = json.loads(stream.read())
        text = json.dumps(document, ensure_ascii=False)
        if _LONE_SURROGATE.search(text):
            # Half an emoji, which JavaScript leaves when it cuts a string. No
            # view or answer can encode it.
            document = json.loads(_LONE_SURROGATE.sub("\ufffd", text))
        return document
    except (ValueError, RecursionError) as exc:
        raise ViewQueryError(
            "this output is not a complete JSON document; use tool_output.search without view"
        ) from exc


def subtree(document: Any, path: str) -> Any:
    node = document
    for part in parse_path(path):
        if isinstance(part, int) and isinstance(node, list):
            if not -len(node) <= part < len(node):
                raise ViewQueryError(
                    f"json_path {path!r}: index {part} is out of range"
                )
            node = node[part]
        elif isinstance(part, str) and isinstance(node, dict):
            if part not in node:
                keys = ", ".join(list(node)[:20])
                raise ViewQueryError(
                    f"json_path {path!r}: no key {part!r} here; keys: {keys}"
                )
            node = node[part]
        elif isinstance(part, str) and isinstance(node, list) and part.isdigit():
            return subtree(node, "$[" + part + "]")
        else:
            raise ViewQueryError(
                f"json_path {path!r}: cannot step into {type(node).__name__} with {part!r}"
            )
    return node


def pretty_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def looks_like_json(head: str, media_type: str) -> bool:
    stripped = head.lstrip("﻿ \t\r\n")
    if not stripped:
        return False
    if media_type.split(";", 1)[0].strip().endswith("json"):
        return stripped[0] in '{["'
    return stripped[0] in "{[" and (
        stripped[0] == "{"
        and re.match(r'\{\s*("|\})', stripped) is not None
        or stripped[0] == "["
        and re.match(r"\[\s*[\[{\"\d\-tfn\]]", stripped) is not None
    )


def _type_of(value: Any) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return "number"
    return "string"


def _scalar_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


class JsonView:
    name = "json"
    version = 1
    summary = "each JSON node with its json_path; read a subtree with tool_output.read json_path"

    def __init__(self) -> None:
        fields = {
            "json_path": FieldSpec("path", "text", ("eq", "in", "prefix", "contains")),
            "key": FieldSpec(
                "key",
                "text",
                ("eq", "in", "prefix", "contains"),
                "object key or array index",
            ),
            "type": FieldSpec(
                "type",
                "text",
                ("eq", "in"),
                "object, array, string, number, boolean or null",
            ),
            "value": FieldSpec(
                "value",
                "text",
                ("eq", "in", "prefix", "contains"),
                "scalar value; containers show compact JSON",
            ),
            "depth": FieldSpec("depth", "int", ("eq", "range")),
        }
        self.records = {
            "node": RecordSpec(
                kind="node",
                table="nodes",
                fields=fields,
                render=self._render,
                match_text=lambda row: (row["key"] or "", row["value"] or ""),
            )
        }

    def sniff(self, head: str, *, media_type: str) -> bool:
        return looks_like_json(head, media_type)

    def record_kind(self, predicates: list[Any]) -> str:
        return "node"

    @staticmethod
    def _render(row: sqlite3.Row) -> dict[str, Any]:
        record: dict[str, Any] = {
            "json_path": row["path"],
            "type": row["type"],
            "value": redacted_display(_truncate(row["value"] or "", _SHOWN_VALUE)),
        }
        if row["type"] in {"object", "array"}:
            record["size"] = row["size"]
        return record

    def build(
        self, stream: BinaryIO, db: sqlite3.Connection, *, deadline: float
    ) -> None:
        data = stream.read(JSON_VIEW_MAX_BYTES + 1)
        document = load_document(_Bytes(data), len(data))
        db.execute(
            "CREATE TABLE nodes (id INTEGER PRIMARY KEY, path TEXT, key TEXT, "
            "type TEXT, value TEXT, size INTEGER, depth INTEGER)"
        )
        rows: list[tuple[str, str, str, str, int | None, int]] = []
        stack: list[tuple[list[str | int], Any]] = [([], document)]
        count = 0
        while stack:
            parts, node = stack.pop()
            kind = _type_of(node)
            if parts:
                if kind in {"object", "array"}:
                    value = _truncate(
                        json.dumps(node, ensure_ascii=False, separators=(",", ":")),
                        200,
                    )
                    size: int | None = len(node)
                else:
                    value = _truncate(_scalar_text(node), _STORED_VALUE)
                    size = None
                last = parts[-1]
                rows.append(
                    (format_path(parts), str(last), kind, value, size, len(parts))
                )
            if isinstance(node, dict):
                stack.extend(
                    (parts + [key], child)
                    for key, child in reversed(list(node.items()))
                )
            elif isinstance(node, list):
                stack.extend(
                    (parts + [index], child)
                    for index, child in reversed(list(enumerate(node)))
                )
            count += 1
            if len(rows) >= 5000:
                db.executemany(
                    "INSERT INTO nodes (path, key, type, value, size, depth) VALUES (?,?,?,?,?,?)",
                    rows,
                )
                rows.clear()
                check_deadline(deadline)
        if rows:
            db.executemany(
                "INSERT INTO nodes (path, key, type, value, size, depth) VALUES (?,?,?,?,?,?)",
                rows,
            )
        db.execute("CREATE INDEX nodes_key ON nodes(key)")
        db.execute("CREATE INDEX nodes_path ON nodes(path)")


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, size: int = -1) -> bytes:
        return self._data


JSON_VIEW = JsonView()
