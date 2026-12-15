"""The symbols view: symbol tables from nm, llvm-nm and rz-bin/rabin2 -s."""

from __future__ import annotations

import re
import sqlite3
from typing import Any, BinaryIO

from ..redaction import redacted_display
from . import FieldSpec, RecordSpec, address_key, address_text, iter_text_lines

# `0000000100003f40 T _main`, `                 U _printf`, optional `file: ` prefix
_NM = re.compile(
    r"^(?:(?P<file>[^\s:]+):\s*)?(?:(?P<address>[0-9A-Fa-f]{8,16})|\s{8,16})\s(?P<type>[A-Za-z?\-])\s(?P<name>\S.*?)\s*$"
)
# nm -m: `0000000100003f40 (__TEXT,__text) external _main`
_NM_M = re.compile(
    r"^(?:(?P<file>[^\s:]+):\s*)?(?:(?P<address>[0-9A-Fa-f]{8,16})\s|\s+)\((?P<section>[^)]*)\)\s+(?P<rest>.+?)\s*$"
)
_FROM_LIBRARY = re.compile(r"^(?P<body>.*?)\s+\(from (?P<library>[^)]+)\)$")
_ATTRIBUTE_WORDS = {
    "weak",
    "private",
    "external",
    "non-external",
    "[no",
    "dead",
    "strip]",
    "[referenced",
    "dynamically]",
    "(was",
    "a",
    "external)",
    "[alt",
    "entry]",
    "[cold",
    "func]",
    "[symbol",
    "resolver]",
    "automatically",
    "hidden",
    "definition",
    "[weak",
    "def]",
}
_RZ_HEADER = re.compile(
    r"^\s*nth\s+paddr\s+vaddr\s+bind\s+type\s+size\s+lib\s+name\s*$"
)


def _parse_nm_m(match: re.Match[str]) -> tuple[Any, ...] | None:
    rest = match.group("rest")
    library = None
    if found := _FROM_LIBRARY.match(rest):
        rest, library = found.group("body"), found.group("library")
    words = rest.split()
    if not words:
        return None
    attributes: list[str] = []
    while len(words) > 1 and (words[0] in _ATTRIBUTE_WORDS or words[0].startswith("[")):
        attributes.append(words.pop(0))
        while (
            attributes[-1].startswith("[")
            and not attributes[-1].endswith("]")
            and len(words) > 1
        ):
            attributes[-1] += " " + words.pop(0)
    name = " ".join(words)
    section = match.group("section")
    address = match.group("address")
    defined = (
        address is not None
        and section not in {"undefined", "absolute"}
        or section == "absolute"
    )
    external = (
        any(a in {"external"} for a in attributes) and "non-external" not in attributes
    )
    return (
        name,
        address_key(address) if address else None,
        " ".join(attributes) or None,
        int(defined),
        int(external),
        section,
        library,
    )


def _parse_nm(match: re.Match[str]) -> tuple[Any, ...]:
    kind = match.group("type")
    address = match.group("address")
    defined = (
        kind not in {"U", "u", "w", "v"} or address is not None and kind in {"w", "v"}
    )
    return (
        match.group("name"),
        address_key(address) if address else None,
        kind,
        int(bool(defined) and kind not in {"U"}),
        int(kind.isupper()),
        None,
        None,
    )


class _RizinTable:
    def __init__(self, header: str) -> None:
        self.columns = {
            name: header.index(name)
            for name in ("nth", "paddr", "vaddr", "bind", "type", "size", "lib", "name")
        }

    def parse(self, line: str) -> tuple[Any, ...] | None:
        if not line[: self.columns["paddr"]].strip().isdigit():
            return None

        def cut(start: str, end: str | None) -> str:
            begin = self.columns[start]
            stop = self.columns[end] if end else None
            return line[begin:stop].strip()

        vaddr = cut("vaddr", "bind")
        name = line[self.columns["name"] :].strip()
        if not name:
            parts = line.split()
            name = parts[-1] if parts else ""
        try:
            address = address_key(vaddr) if vaddr.startswith("0x") else None
        except (
            ValueError
        ):  # diagnostic-expected: a symbol without an address is still listed
            address = None
        kind = cut("type", "size")
        bind = cut("bind", "type")
        library = cut("lib", "name") or None
        return (
            name,
            address,
            kind or None,
            int(address is not None and kind.upper() != "IMP"),
            int(bind.upper() in {"GLOBAL", "WEAK"}),
            None,
            library,
        )


class SymbolsView:
    name = "symbols"
    version = 1
    summary = "symbol tables from nm, llvm-nm (-m) or rz-bin/rabin2 -s"

    def __init__(self) -> None:
        fields = {
            "name": FieldSpec("name", "text", ("eq", "in", "prefix", "contains")),
            "address": FieldSpec("address", "address", ("eq", "in", "range")),
            "type": FieldSpec(
                "type",
                "text",
                ("eq", "in", "contains"),
                "nm letter (T, U, D…), nm -m attributes, or rz-bin type",
            ),
            "defined": FieldSpec("defined", "bool", ("eq",)),
            "external": FieldSpec("external", "bool", ("eq",)),
            "section": FieldSpec("section", "text", ("eq", "contains")),
            "library": FieldSpec(
                "library",
                "text",
                ("eq", "contains"),
                "two-level namespace library (nm -m) or rz-bin lib",
            ),
        }
        self.records = {
            "symbol": RecordSpec(
                kind="symbol",
                table="symbols",
                fields=fields,
                render=self._render,
                match_text=lambda row: (row["name"] or "",),
            )
        }

    def record_kind(self, predicates: list[Any]) -> str:
        return "symbol"

    def sniff(self, head: str, *, media_type: str) -> bool:
        lines = [line for line in head.splitlines()[:120] if line.strip()]
        if any(_RZ_HEADER.match(line) for line in lines[:12]):
            return True
        matched = sum(1 for line in lines if _NM.match(line) or _NM_M.match(line))
        return matched >= 5 and matched * 10 >= len(lines) * 6

    @staticmethod
    def _render(row: sqlite3.Row) -> dict[str, Any]:
        record: dict[str, Any] = {
            "name": redacted_display(row["name"] or ""),
            "address": address_text(row["address"]),
            "type": row["type"],
            "defined": bool(row["defined"]),
            "line": row["line"],
        }
        if row["section"]:
            record["section"] = row["section"]
        if row["library"]:
            record["library"] = row["library"]
        return record

    def build(
        self, stream: BinaryIO, db: sqlite3.Connection, *, deadline: float
    ) -> None:
        db.execute(
            "CREATE TABLE symbols (id INTEGER PRIMARY KEY, name TEXT, address TEXT, type TEXT, "
            "defined INTEGER, external INTEGER, section TEXT, library TEXT, line INTEGER)"
        )
        rows: list[tuple[Any, ...]] = []
        table: _RizinTable | None = None
        for line_no, text in iter_text_lines(stream, deadline=deadline):
            if not text.strip():
                continue
            if _RZ_HEADER.match(text):
                table = _RizinTable(text)
                continue
            parsed: tuple[Any, ...] | None = None
            if table is not None:
                parsed = table.parse(text)
            if parsed is None and (match := _NM_M.match(text)):
                parsed = _parse_nm_m(match)
            if parsed is None and (match := _NM.match(text)):
                parsed = _parse_nm(match)
            if parsed is None:
                continue
            rows.append((*parsed, line_no))
            if len(rows) >= 5000:
                db.executemany(
                    "INSERT INTO symbols (name, address, type, defined, external, section, library, line) VALUES (?,?,?,?,?,?,?,?)",
                    rows,
                )
                rows.clear()
        if rows:
            db.executemany(
                "INSERT INTO symbols (name, address, type, defined, external, section, library, line) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
        db.execute("CREATE INDEX symbols_name ON symbols(name)")
        db.execute("CREATE INDEX symbols_address ON symbols(address)")


SYMBOLS = SymbolsView()
