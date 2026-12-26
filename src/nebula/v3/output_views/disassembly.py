"""The disassembly view: functions and instructions from disassembler text.

Dialects, all mapped onto the same records:

* llvm-objdump / GNU objdump ``-d``: ``<sym>:`` headers and
  ``addr: bytes<TAB>mnemonic<TAB>operands`` lines;
* llvm-objdump ``--macho`` and ``otool -tV``: a ``(__TEXT,__text) section``
  line, ``_sym:`` labels, and ``addr:`` (objdump) or ``addr<TAB>`` (otool)
  instruction lines;
* rizin / radare2 ``pd``/``pdf`` text, with or without box drawing and the
  bytes column.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, BinaryIO

from ..redaction import redacted_display
from . import (
    FieldSpec,
    RecordSpec,
    address_key,
    address_text,
    iter_text_lines,
)

_SECTION_OBJDUMP = re.compile(r"^Disassembly of section (\S+?):\s*$")
_SECTION_MACHO = re.compile(r"^\(([^,()\s]+,[^,()\s]+)\) section\s*$")
_OBJDUMP_FUNCTION = re.compile(r"^([0-9A-Fa-f]{1,16}) <(.+)>:\s*$")
_LABEL = re.compile(r"^([^\s/(][^/]*?):\s*$")
_OBJDUMP_INSN = re.compile(r"^\s*([0-9A-Fa-f]{1,16}):\s*(.*)$")
_OTOOL_INSN = re.compile(r"^([0-9A-Fa-f]{8,16})\t(\S+)(?:[ \t]+(.*))?$")
_RIZIN_INSN = re.compile(
    r"^(?P<prefix>[^0-9A-Za-z;]*?)(?P<address>0x[0-9A-Fa-f]{1,16})\s+"
    r"(?:(?P<bytes>[0-9A-Fa-f]{4,})\s{2,})?(?P<mnemonic>[a-z][\w.]*)(?:\s+(?P<operands>.*?))?\s*$"
)
_RIZIN_FUNCTION = re.compile(r"^[\s│|]*[┌/]\s*\d+:\s*(?P<rest>.*)$")
_RIZIN_LABEL = re.compile(r"^\s*;--\s+(\S+?):?\s*$")
_RAW_BYTES = re.compile(
    r"^(?:[0-9A-Fa-f]{2}\s)*[0-9A-Fa-f]{2}$|^[0-9A-Fa-f]{8}(?:\s[0-9A-Fa-f]{8})*$"
)
_BRANCH = re.compile(
    r"^(?:bl?|blr\w*|br\w*|b\.\w+|bc\.\w+|cbn?z|tbn?z|call\w*|jmp\w*|j[a-z]{1,4}|"
    r"bra\w*|blra\w*|jal\w*|jr|beq\w*|bne\w*|bgt\w*|blt\w*|bge\w*|ble\w*)$",
    re.IGNORECASE,
)
_TARGET_TOKEN = re.compile(r"^(?:0x[0-9A-Fa-f]{1,16}|[0-9A-Fa-f]{4,16})$")
_ANGLE_SYMBOL = re.compile(r"<([^<>+]+)(?:\+0x[0-9A-Fa-f]+)?>")
_STUB_COMMENT = re.compile(r"symbol stub for:\s*(\S+)")
_RIZIN_SYMBOL = re.compile(
    r"^(?:sym|fcn|imp|reloc|loc|sub|method|func|obj)\.[\w.$@:<>~-]+$|^_[\w$.@]+$"
)


def _split_comment(operands: str) -> tuple[str, str]:
    for marker in (" ; ", "\t; ", " // ", "\t//", "  ;"):
        index = operands.find(marker)
        if index >= 0:
            return operands[:index].rstrip(), operands[index:].strip(" \t;/")
    if operands.startswith(";"):
        return "", operands.strip(" ;")
    return operands, ""


def _targets(
    mnemonic: str, operands: str, comment: str
) -> tuple[str | None, str | None]:
    if not _BRANCH.match(mnemonic):
        return None, None
    symbol = None
    angle = _ANGLE_SYMBOL.search(operands) or _ANGLE_SYMBOL.search(comment)
    if angle:
        symbol = angle.group(1).strip()
    elif stub := _STUB_COMMENT.search(comment):
        symbol = stub.group(1)
    target = None
    plain = _ANGLE_SYMBOL.sub(" ", operands)
    for token in re.split(r"[\s,\[\]]+", plain):
        if not token:
            continue
        if symbol is None and _RIZIN_SYMBOL.match(token):
            symbol = token
        if _TARGET_TOKEN.match(token):
            try:
                target = address_key(token)
            except (
                ValueError
            ):  # diagnostic-expected: an operand that is not an address has no target
                pass
    if symbol is None and comment:
        first = comment.split()[0] if comment.split() else ""
        if _RIZIN_SYMBOL.match(first):
            symbol = first
    return target, symbol


class _Builder:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.section: str | None = None
        self.seen_section = False
        self.function_id: int | None = None
        self.function_name: str | None = None
        self.function_start: str | None = None
        self.function_line = 0
        self.last_address: str | None = None
        self.last_size = 4
        self.last_line = 0
        self.count = 0
        self.functions: list[tuple[Any, ...]] = []
        self.instructions: list[tuple[Any, ...]] = []
        self.next_function_id = 1
        self.boxed = False
        self.first_address: str | None = None

    def start_function(self, name: str, address: str | None, line: int) -> None:
        self.finish_function()
        self.function_id = self.next_function_id
        self.next_function_id += 1
        self.function_name = name
        self.function_start = address
        self.function_line = line
        self.last_address = None
        self.count = 0

    def finish_function(self) -> None:
        if self.function_id is None:
            return
        if self.count:
            start = self.function_start or self.first_address
            end_value = int(self.last_address or start, 16) + self.last_size
            end = f"{min(end_value, (1 << 64) - 1):016x}"
            self.functions.append(
                (
                    self.function_id,
                    self.function_name,
                    start,
                    end,
                    self.section,
                    self.function_line,
                    self.last_line,
                    self.count,
                )
            )
        self.function_id = None

    def instruction(
        self,
        address: str,
        raw_bytes: str | None,
        mnemonic: str,
        operands: str,
        line: int,
    ) -> None:
        try:
            key = address_key(address)
        except (
            ValueError
        ):  # diagnostic-expected: a line with no usable address is not indexed
            return
        if self.function_id is None:
            self.start_function(f"(unnamed at {address_text(key)})", key, line)
        if self.count == 0:
            self.first_address = key
            if self.function_start is None:
                self.function_start = key
        operands, comment = _split_comment(operands.strip())
        target, symbol = _targets(mnemonic, operands, comment)
        self.instructions.append(
            (
                key,
                mnemonic.lower(),
                operands[:400],
                comment[:200] or None,
                target,
                symbol,
                self.function_id,
                line,
            )
        )
        size = 4
        if raw_bytes:
            compact = raw_bytes.replace(" ", "")
            size = max(1, len(compact) // 2)
        self.last_address = key
        self.last_size = size
        self.last_line = line
        self.count += 1
        if len(self.instructions) >= 5000:
            self.flush()

    def flush(self) -> None:
        if self.instructions:
            self.db.executemany(
                "INSERT INTO instructions (address, mnemonic, operands, comment, target, "
                "target_symbol, function_id, line) VALUES (?,?,?,?,?,?,?,?)",
                self.instructions,
            )
            self.instructions.clear()
        if self.functions:
            self.db.executemany(
                "INSERT INTO functions (id, name, start, end, section, line_start, line_end, "
                "instruction_count) VALUES (?,?,?,?,?,?,?,?)",
                self.functions,
            )
            self.functions.clear()

    def line(self, line_no: int, text: str) -> None:
        if not text.strip():
            return
        if match := _SECTION_OBJDUMP.match(text):
            self.finish_function()
            self.section, self.seen_section = match.group(1), True
            return
        if match := _SECTION_MACHO.match(text):
            self.finish_function()
            self.section, self.seen_section = match.group(1), True
            return
        if match := _OBJDUMP_FUNCTION.match(text):
            self.start_function(match.group(2), address_key(match.group(1)), line_no)
            return
        if match := _RIZIN_FUNCTION.match(text):
            rest = match.group("rest")
            names = re.findall(r"([^\s(]+)\s*\(", rest)
            name = names[0] if names else (rest.split()[-1] if rest.split() else "fcn")
            self.start_function(name, None, line_no)
            self.boxed = True
            return
        if match := _RIZIN_LABEL.match(text):
            if not self.boxed or self.function_id is None:
                self.start_function(match.group(1), None, line_no)
            return
        if match := _OTOOL_INSN.match(text):
            operands = match.group(3) or ""
            self.instruction(match.group(1), None, match.group(2), operands, line_no)
            return
        if "0x" in text and (match := _RIZIN_INSN.match(text)):
            prefix = match.group("prefix")
            if text.lstrip().startswith(("└", "\\")):
                self.boxed = False
            if prefix.strip() == "" or set(prefix.strip()) <= set(
                "│|┌└├╎:.`'<>-=~^*/\\ ┐┘─"
            ):
                self.instruction(
                    match.group("address"),
                    match.group("bytes"),
                    match.group("mnemonic"),
                    match.group("operands") or "",
                    line_no,
                )
                return
        if match := _OBJDUMP_INSN.match(text):
            rest = match.group(2)
            parts = [part.strip() for part in rest.split("\t") if part.strip()]
            raw_bytes = None
            if parts and _RAW_BYTES.match(parts[0]) and len(parts) > 1:
                raw_bytes = parts.pop(0)
            elif len(parts) == 1:
                tokens = parts[0].split()
                if all(re.fullmatch(r"[0-9A-Fa-f]{2}", token) for token in tokens):
                    # GNU objdump wraps a long instruction's bytes onto a line
                    # of their own.
                    return
                byte_tokens = []
                while (
                    tokens
                    and re.fullmatch(r"[0-9A-Fa-f]{2}", tokens[0])
                    and len(tokens) > 1
                ):
                    byte_tokens.append(tokens.pop(0))
                raw_bytes = " ".join(byte_tokens) or None
                parts = [" ".join(tokens)] if tokens else []
            if not parts:
                return
            head = parts[0].split(None, 1)
            mnemonic = head[0]
            operands = " ".join(([head[1]] if len(head) > 1 else []) + parts[1:])
            if re.fullmatch(r"[A-Za-z][\w.]*", mnemonic):
                self.instruction(match.group(1), raw_bytes, mnemonic, operands, line_no)
            return
        if self.seen_section and (match := _LABEL.match(text)):
            label = match.group(1)
            if "file format" not in label and not label.startswith("Disassembly"):
                self.start_function(label, None, line_no)


def _render_function(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "kind": "function",
        "function": redacted_display(row["name"] or ""),
        "start": address_text(row["start"]),
        "end": address_text(row["end"]),
        "section": row["section"],
        "instruction_count": row["instruction_count"],
        "line_start": row["line_start"],
        "line_end": row["line_end"],
    }


class DisassemblyView:
    name = "disassembly"
    version = 1
    summary = (
        "functions and instructions from llvm-objdump, otool -tV or rizin pd/pdf text; "
        "read a whole function with tool_output.read function"
    )

    def __init__(self) -> None:
        function_fields = {
            "function": FieldSpec(
                "name",
                "text",
                ("eq", "in", "prefix", "contains"),
                "function or symbol name",
            ),
            "address": FieldSpec(
                "start:end",
                "address",
                ("covers", "eq", "range"),
                "covers finds the function containing an address",
            ),
            "section": FieldSpec("section", "text", ("eq", "contains")),
            "instruction_count": FieldSpec("instruction_count", "int", ("eq", "range")),
        }
        instruction_fields = {
            "address": FieldSpec("address", "address", ("eq", "range", "in")),
            "mnemonic": FieldSpec("mnemonic", "text", ("eq", "in", "prefix")),
            "operands": FieldSpec("operands", "text", ("contains", "eq", "prefix")),
            "comment": FieldSpec("comment", "text", ("contains",)),
            "target": FieldSpec(
                "target",
                "address",
                ("eq", "in", "range"),
                "branch or call target address",
            ),
            "target_symbol": FieldSpec(
                "target_symbol",
                "text",
                ("eq", "in", "prefix", "contains"),
                "branch or call target name",
            ),
            "function": FieldSpec(
                "function_name", "text", ("eq", "in", "prefix", "contains")
            ),
        }
        self.records = {
            "function": RecordSpec(
                kind="function",
                table="functions",
                fields=function_fields,
                render=_render_function,
                match_text=lambda row: (row["name"] or "",),
            ),
            "instruction": RecordSpec(
                kind="instruction",
                table="instruction_rows",
                fields=instruction_fields,
                render=self._render_instruction,
                match_text=lambda row: (
                    f"{row['mnemonic']} {row['operands'] or ''}",
                    row["comment"] or "",
                    row["target_symbol"] or "",
                ),
            ),
        }

    def sniff(self, head: str, *, media_type: str) -> bool:
        lines = [line for line in head.splitlines()[:120] if line.strip()]
        if len(lines) < 3:
            return False
        markers = any(
            _SECTION_OBJDUMP.match(line)
            or _SECTION_MACHO.match(line)
            or _OBJDUMP_FUNCTION.match(line)
            or _RIZIN_FUNCTION.match(line)
            for line in lines
        )
        instructions = 0
        for line in lines:
            if _OTOOL_INSN.match(line):
                instructions += 1
            elif "0x" in line and _RIZIN_INSN.match(line):
                instructions += 1
            elif (match := _OBJDUMP_INSN.match(line)) and "\t" in match.group(2):
                instructions += 1
        return instructions >= 5 and (markers or instructions * 2 >= len(lines))

    def record_kind(self, predicates: list[Any]) -> str:
        fields = {p.field for p in predicates}
        if any(p.op == "covers" for p in predicates):
            return "function"
        if fields <= {"function", "section", "instruction_count"}:
            return "function"
        return "instruction"

    @staticmethod
    def _render_instruction(row: sqlite3.Row) -> dict[str, Any]:
        record: dict[str, Any] = {
            "kind": "instruction",
            "address": address_text(row["address"]),
            "mnemonic": row["mnemonic"],
            "operands": redacted_display(row["operands"] or ""),
            "function": redacted_display(row["function_name"] or ""),
            "line": row["line"],
        }
        if row["comment"]:
            record["comment"] = redacted_display(row["comment"][:160])
        if row["target"]:
            record["target"] = address_text(row["target"])
        if row["target_symbol"]:
            record["target_symbol"] = redacted_display(row["target_symbol"])
        return record

    def build(
        self, stream: BinaryIO, db: sqlite3.Connection, *, deadline: float
    ) -> None:
        db.execute(
            "CREATE TABLE functions (id INTEGER PRIMARY KEY, name TEXT, start TEXT, end TEXT, "
            "section TEXT, line_start INTEGER, line_end INTEGER, instruction_count INTEGER)"
        )
        db.execute(
            "CREATE TABLE instructions (id INTEGER PRIMARY KEY, address TEXT, mnemonic TEXT, "
            "operands TEXT, comment TEXT, target TEXT, target_symbol TEXT, function_id INTEGER, "
            "line INTEGER)"
        )
        builder = _Builder(db)
        for line_no, text in iter_text_lines(stream, deadline=deadline):
            builder.line(line_no, text)
        builder.finish_function()
        builder.flush()
        db.execute(
            "CREATE VIEW instruction_rows AS SELECT instructions.*, functions.name AS function_name "
            "FROM instructions LEFT JOIN functions ON functions.id = instructions.function_id"
        )
        for statement in (
            "CREATE INDEX functions_name ON functions(name)",
            "CREATE INDEX functions_start ON functions(start)",
            "CREATE INDEX instructions_address ON instructions(address)",
            "CREATE INDEX instructions_target ON instructions(target)",
            "CREATE INDEX instructions_target_symbol ON instructions(target_symbol)",
            "CREATE INDEX instructions_mnemonic ON instructions(mnemonic)",
        ):
            db.execute(statement)


DISASSEMBLY = DisassemblyView()
