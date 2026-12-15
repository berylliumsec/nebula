# Tool-aware search over tool output

Status: design proposal, not implemented. Owner: Core tool output
(`src/nebula/v3/tool_results.py`, `src/nebula/v3/tools.py`).

## Goal

Agents should be able to ask for exactly the part of a tool result they need,
and get only that back. Every extra search, every wasted zero-match search,
and every 8 KiB page read to find something is paid for in input tokens on
every later turn of the conversation. Success is measured as **fewer bytes
returned to the model per answered lookup**, and fewer calls per lookup.

## Summary

`tool_output.search` treats every artifact as lines of text. That works for
most output, but three kinds of output cost agents many extra calls and
tokens:

1. **Command output hidden in base64.** Some MCP shell tools report a
   command's streams as `stdout_base64`/`stderr_base64` strings inside a JSON
   envelope. Core lifts plain `stdout`/`stderr`/`output` strings into their
   own text artifacts (`_mcp_text_fields` in `tools.py`), but not base64
   ones. The real output is therefore never searchable. Agents end up
   searching for the envelope's keys (`stdout_base64`, `expires_at`) instead
   of the output, and get nothing usable back. This is the largest single
   cause of wasted searches.
2. **Large JSON results stored on one line.** When a tool returns JSON larger
   than the inline limit (about 8 KiB, `MAX_EXCERPT_BYTES`), Core keeps it out
   of the model's context. It saves the full JSON as an artifact
   (`preserve_oversized_model_result`) and gives the model a receipt instead.
   That JSON is serialized minified, as **one line**. Butler's
   `nebula.capabilities.*` tools and large MCP tool results produce most of
   these.

   A line search can only return that one line, cut to 384 bytes, so the agent
   pages through it with `tool_output.read` 8 KiB at a time, using in-line
   cursors. Most of what those pages return is JSON the agent did not ask for.
3. **Disassembly and symbol dumps** from `llvm-objdump`, `otool`, `rizin` and
   `nm`. These artifacts can run to tens of megabytes. A line search
   has to be repeated to locate a function, often runs out of the 5 s search
   budget, and cannot return "the whole function around this address", so
   agents ask for more context than `context_lines` (max 5) allows.

This design adds **views**: a structured interpretation of an artifact that
Core detects by sniffing it and builds on demand. Agents query a view with
filters through the existing `tool_output.search` and `tool_output.read`.
Each result points back to raw line numbers, so the agent can still read the
tool's real output.

- **First phase:** decode base64 stream fields at capture, search JSON as
  pretty-printed lines, add the `json` view, and fix the misuse patterns that
  return nothing (see "Generic search fixes"). These cover most of the
  search volume and need no tool detection.
- **First tool-specific parser:** the `disassembly` view, starting with the
  `llvm-objdump --macho` and `otool -tV` dialects, with a `symbols` view for
  `nm`/`llvm-nm` alongside.
- Everything else keeps the generic search, which gains small fixes that
  apply to all tools.

## Scope

Out of scope:

- **Results that are already queryable.** Typed research results reached
  through `research_result_describe/query/read` (`automation_tools.py`), and
  MCP servers that expose their own fact queries, are already structured.
  Their output is not re-parsed here.
- **Secret redaction**, which is handled separately on
  `claude/tool-output-fast-redaction`.

In scope is output that reaches the model **only** through
`tool_output.search`/`read`. That means ad-hoc commands agents run through
`run_command`, SSH `run_command`, MCP shell tools and harness shells, plus
Nebula and MCP tools whose oversized JSON results are saved as artifacts.

## Ranking

The ranking was set from an analysis of real `tool_output.search`/`read`
usage. That analysis looked at searches per artifact, zero-match rate,
budget exhaustion, in-line read cursors, artifact size, schema-limit errors
and query shape. Its figures are operator data and are kept outside this
repository. The reasons below are stated as properties of the output.

| Rank | View | Why |
|-----:|------|-----|
| 1 | Base64 stream decoding (capture-time, not a view) | MCP shell output in `*_base64` fields is the most-searched output that cannot be searched at all. Agents search the envelope's keys and get nothing. |
| 2 | `json` (generic, by content) plus pretty-printed line search | Butler and MCP JSON results are the largest share of searches. Single-line storage makes line search and paged reads return mostly unwanted bytes, and JSON keys and field names are a large share of queries. |
| 3 | Query-misuse fixes (generic) | A literal query containing `|` almost always returns zero matches, because the model expected alternation. Agents also hit schema-limit errors, and read-cursor errors (an invalid cursor, or a cursor combined with `starting_line`) cost a turn each. |
| 4 | `disassembly` (`llvm-objdump`, `otool`, `rizin` text) | Binary-analysis tools are a small share of searches but have the highest cost per search: repeated searches, budget exhaustion, very large artifacts, schema-limit errors. Agents query by address, symbol, mnemonic and call target, which map directly to fields. |
| 5 | `symbols` (`nm`, `llvm-nm`, `rz-bin -s`) | Repeated symbol-name searches over large artifacts. Cheap to build on the `disassembly` parsing. |
| — | everything else | Generic search plus the fixes below. This covers `python3`, `cat`/`sed`, `grep`/`rg`, `git`, `strings`, `codesign`, `lldb`, system-state tools and logs: small outputs, about one search each, little budget pressure. |

Not built:

- **Ghidra dump parsing.** Nebula has no Ghidra integration. If agents should
  use Ghidra, the right shape is a query tool over Ghidra's own database
  (functions, xrefs, strings, types) through an MCP server, not text search.
- **angr output parsing.** angr is used from Python scripts, whose output is
  whatever the script prints.

## Design

### Views

A view is a named, versioned interpretation of one artifact:

```python
class OutputView(Protocol):
    name: str            # "json", "disassembly", "symbols"
    version: int         # bump to invalidate stored indexes
    filters: Mapping[str, FilterSpec]   # advertised fields and operators

    def sniff(self, head: str, *, media_type: str | None) -> bool: ...
    def build(self, db: sqlite3.Connection, lines: Iterator[tuple[int, str]], *, deadline: float) -> None: ...
```

- **`sniff`** runs at capture time on the first 8 KiB of each searchable
  artifact. Only content decides; the command text is not used. For example,
  the objdump dialect is recognized by `Disassembly of section` plus
  `<sym>:` headers, and otool by `(__TEXT,__text) section`. Output piped
  through `grep` lacks the headers, so it is not mistaken for a full dump.
- **`build`** runs the first time an agent queries the view, not at capture.
  Only a small fraction of disassembly calls are ever searched, so indexing
  every dump at capture would waste work and memory. The index is a SQLite
  file in a cache beside the artifact store,
  `derived/output-views/<sha256>.<view>.v<version>.sqlite`. It is keyed by
  content, so identical outputs share one index, and a new view version
  builds a new file. Artifacts are immutable, so an index never goes stale.
  The file is built under a temporary name and renamed into place, with a
  per-key lock so concurrent first queries build it once.
- **Where it lives.** Views live in Core, in a new package
  `src/nebula/v3/output_views/` with one module per view and a static registry.
  They are not a third-party plugin interface:
  - Parsers need the same ownership checks, artifact store and budgets as
    `ToolOutputService`.
  - There are three views, not dozens.
  - MCP servers that want structure can already return JSON, which the `json`
    view covers.
  - A plugin interface can come later if a view outside Core is ever needed.

### Records and filters

Every record carries `artifact_id`, `line_start` and `line_end`, which point
into the **raw** artifact so `tool_output.read` can show the tool's real
output. Filter operators:

- `eq`, `in`
- `prefix` and `contains` (for names)
- `range` (inclusive `[lo, hi]`, for addresses and integers)
- `covers` (for an address: the record whose `[start, end)` holds it)

#### `json`

- **Records:** one record per node (objects and arrays too), with fields
  `json_path` (for example `$.items[3].status`), `key`, `type`, `value`
  (scalars, or compact JSON for containers, truncated to 256 bytes) and
  `depth`.
- **Filters:** any field with `eq`/`in`/`prefix`/`contains`, `depth` with
  `range`, plus the existing `literal`/`regex` query applied to key and value.
- **Results:** one record per matching node with its `json_path`, instead of
  a 384-byte slice of a 100 KB line. The path is then read with `json_path`.
- **Read:** `tool_output.read` gains `json_path`, which returns the
  pretty-printed subtree at that path, paged with the existing cursor. A
  path that does not exist lists the keys that do.
- **Sniff:** media type `application/json`, or a first non-space byte of `{`
  or `[`.
- **Build:** `json.loads` on artifacts up to 32 MiB; larger ones keep the
  generic search. No new dependency.

#### `disassembly`

There are two record kinds.

**`function`** fields:

- `name` and `demangled`
- `start` and `end` (int)
- `section`
- `instruction_count`
- `line_start` and `line_end`

**`instruction`** fields:

- `address` and `function`
- `mnemonic` and `operands`
- `target` (int, for branches, calls and `adrp`/`add` pairs where the tool
  printed one) and `target_symbol`
- `line`

**Filters.** Each line is one question agents asked in the evidence:

- `function` with `eq`/`prefix`/`contains`, or `address` with `covers`: "show
  me the function at 0x…". This replaces `context_lines: 12`.
- `address` with `eq`/`range`.
- `mnemonic` with `eq`/`in` (for example `bl`, `blr`, `svc`, `pac*` with
  `prefix`).
- `target_symbol` or `target` with `eq`/`in`: "who calls `_foo`", which
  replaces regex alternations over call sites.
- `operands` with `contains`.

**Results.** Function hits return the header plus the first and last
instruction lines. Instruction hits return the line and its function. Both
are bounded like today's matches.

**Reading a function.** `tool_output.read` gains
`function: {name | address}`. It reads that function's raw lines in pages of
`MAX_TOOL_OUTPUT_READ_LINES`. It also tells the agent the function's total
line count up front, so it can decide whether to page.

**Dialects.** Each dialect is a small line grammar, and all of them map to the
same records:

- `llvm-objdump -d` / `--macho --disassemble`, including `--no-show-raw-insn`
  and `--print-imm-hex`
- `otool -tV`
- rizin `pd`/`pdf` text

Rizin JSON commands (`pdfj`, `aflj`, `isj`) are JSON and get the `json` view
without extra work.

#### `symbols`

- **Fields:** `name`, `demangled`, `address` (int or null for undefined),
  `type` (the nm letter), `defined` (bool), `external` (bool), `section`,
  `library` (from `nm -m` two-level namespace), and `line`.
- **Filters:** `name` (`eq`/`prefix`/`contains`), `address` (`eq`/`range`),
  `type` (`in`), `defined`, `library` (`eq`).
- **Dialects:** `nm`/`llvm-nm` default, `-m`, `--demangle`, `-n`, and `rz-bin -s`
  text.

### Tool surface

There are no new tools. Agents already reach for `tool_output.search` and
`tool_output.read`, and a new tool name would have to be discovered first.

**`tool_output.search`** gains two optional arguments:

```json
{
  "tool_call_id": "…",
  "view": "disassembly",
  "where": [
    {"field": "target_symbol", "op": "eq", "value": "_example_send_message"},
    {"field": "mnemonic", "op": "in", "value": ["bl", "b"]}
  ],
  "query": "optional literal/regex, applied to the raw line as today",
  "match_limit": 20,
  "cursor": null
}
```

- **Shape.** `where` uses the same shape as `research_result_query` (`field`,
  `op`, `value`, at most 16 predicates), so agents that know one know the
  other. `query` becomes optional when `where` is present.
- **Errors.** An unknown view, field or operator returns a validation error
  that lists the advertised fields and operators. An agent can then correct
  itself in one turn without a separate describe call.
- **Builds.** The first `view` query on an artifact builds the index
  (measured below) and records `index_built_ms` in the result.

**`tool_output.read`** gains optional `json_path` or `function`. They are
mutually exclusive with `starting_line`.

**Output.** The result schema becomes `nebula.tool-output.search/v2`. It adds
`view` and a `records` list, where each record has the view's fields plus
`artifact_id`, `stream` and `line`. It still has `continuation_cursor`,
`truncated` and `reason`. A v1-shaped result (`matches`) is still returned
when `view` is absent.

### Discoverability

A model learns about views in three places. All three are short.

1. **The receipt.** `ToolArtifactRef` gains `views: list[str]` (empty by
   default and omitted when empty) from the capture-time sniff, and the
   compact replayed receipt keeps it. The receipt's `next_actions` then adds
   `tool_output.search view=<name>`, also when a small text block was
   previewed in full beside a large structured artifact.
2. **The tool description.** The view names and their fields, added to one
   shared `tool_output.search` schema and description that Core tools, the
   automation runtime, the harness gateway and the HTTP API all use. The
   description and schema grew by about 950 bytes (about 240 tokens) of
   cached prompt prefix.
3. **Generic-search nudges.** When a plain search on an artifact that has a
   view returns zero matches, exhausts the budget or is truncated, `reason`
   adds one line, for example: "this artifact has a disassembly view; filter
   by function, address, mnemonic or target_symbol".

This is agent-facing only. There is no operator setting or UI, so the Nebula
settings assistant catalog does not change, and the product-quality gates for
operator-visible changes do not apply to this work. The implementation PRs
must still check the work block and the transcript rendering of the new
result fields.

### Budgets

- **Results.** The same page budget as today: matches and records are packed
  until `MAX_EXCERPT_BYTES − 2048` (about 6 KiB) or `match_limit` is reached,
  with a cursor for the rest. Record values are truncated (`value` 256 B,
  `operands` 160 B, names 256 B). Function and JSON-subtree reads use the
  existing `tool_output.read` limits (400 lines, 8 KiB, cursor).
- **Index build.** Building has its own deadline of 30 s, separate from the
  5 s search budget, which then applies to the query itself.
  - **Measured locally:** a synthetic 25 MB `llvm-objdump --macho -d` dump
    (659k lines, 10k functions, 639k instructions) parsed into in-memory
    SQLite with indexes in **1.8 s** of pure Python. A "who calls X" query
    then took **0.02 ms**.
  - **For comparison,** a generic regex search over the same artifact can use
    the whole 5 s budget and still need a cursor.
  - **If a build misses its deadline,** the call fails with a message that
    says to use `tool_output.search` without `view`. No artifact is indexed
    twice at once; a per-key lock makes the second caller wait for the first.
- **Storage.** An index is roughly 30–60% of the raw size. Indexes are a
  cache, not artifacts, so they can be deleted and rebuilt, and engagement
  bundle export does not include them.
- **No throttling.** Per `.codex/rules/no-throttling.md`, there is no
  per-agent rate limit or cooldown. Containment stays in Mercury's resource
  limits on the worker.

### Generic search fixes (all tools)

These are small, apply to every tool that keeps the generic search, and come
straight from the evidence:

0. **Decode base64 streams at capture.** Extend `_MCP_TEXT_FIELDS` handling so
   that `stdout_base64`, `stderr_base64` and `output_base64` (strict base64,
   decoded size within the capture limit) are stored as their own `stdout` and
   `stderr` text artifacts, exactly as plain `stdout`/`stderr` strings are
   today. They then get previews, line search and `tool_output.read`.
   - The JSON envelope stays as its own artifact, for provenance.
   - Invalid or binary base64 is left in the envelope.
   - When the envelope sets `stdout_truncated`/`stderr_truncated`, the
     receipt warns that the server truncated that stream.
   - Not built yet: when the envelope says output spilled to a remote file,
     naming the server's own retrieval tool.

1. **Out-of-range limits.** Clamp `context_lines` to 5 and `match_limit` to
   100 with a warning, instead of failing validation. These errors were a
   noticeable share of disassembly searches, and each wasted a turn.
2. **Stream and exit code.** Add `stream` (`stdout`/`stderr`/`generated`) to
   each match, and `exit_code` and `status` of the searched call to the
   result. Agents can then tell an error message from output without a read.
   This covers the bash request.
3. **Raw lines for JSON artifacts.** A one-line JSON artifact larger than
   8 KiB, searched or read without a view, uses its pretty-printed lines
   (`rendering: "pretty_json"`, up to 32 MiB) instead of the single minified
   line. This alone fixes
   most of the in-line read cursors, even for agents that never pass
   `view`.
4. **Literal `|` falls back to alternation.** When a `literal` query contains
   `|` and returns zero matches, run it once more as an alternation of the
   escaped parts, and say so in `reason`. Literal `|` matches (for example
   table borders) keep working, because the fallback runs only on zero.
5. **Cursor errors that teach.**
   - When a read passes both `starting_line` and `continuation_cursor`, the
     cursor wins and the result includes a warning, instead of an error.
   - An invalid or stale cursor error says which call issued valid cursors.
     Read cursors and search cursors are not interchangeable.
   - The error also gives the exact call to restart from: `starting_line`
     taken from the cursor's own line when it can be decoded.
   - These messages now reach the model. Before this change, the failure
     receipt replaced every `tool_output` query error with "Invalid input in
     <field>", which hid the explanation.
6. **Inline small structured results.** Many searched artifacts
   are under 8 KiB, the inline limit. For those, a search costs more than
   showing the result. Preview small JSON structured content in the receipt
   (pretty-printed, within the existing preview budget), as text MCP content
   already is.

## Phased plan

Each phase is its own PR with focused tests (`docs/TEST_SELECTION.md`) and a
disposable LAN Core journey that runs the tool, searches it and reads it with
synthetic fixtures.

**Token metric for every phase.** For each target family, measure the total
bytes of `tool_output.search` and `tool_output.read` results returned per
searched artifact, and the number of those calls per artifact, before and
after. A phase that does not lower both for its families has not met its goal,
whatever the other rates say.

**Phase 0: record result sizes.** Add `result_bytes` and the searched
artifact's view to the stored `tool_output.search`/`read` call metadata. The
full results are already stored, but measuring them takes a full scan of the
tool-call payloads, which takes minutes. A metadata field makes the before/after comparison a cheap query. This lands
first, and the baseline is computed once from the stored results before
Phase 1 ships.

1. **Phase 1: generic fixes and the `json` view.**
   - Work: generic fixes 0–6 (base64 decoding first, since it is the single
     biggest waste), the `output_views` registry, the index-artifact
     plumbing, `view`/`where` on `tool_output.search`, `json_path` on
     `tool_output.read`, `views` on receipts, and nudges.
   - Success in production, over two weeks against the baseline:
     - envelope-key queries (`stdout_base64` and similar) disappear
     - the token metric falls for MCP shell and JSON targets
     - literal queries containing `|` stop returning zero
     - cursor and schema-limit errors drop to near zero
     - in-line read cursors on JSON results become rare (under 10% of reads)
     - the zero-match rate falls
     - no new search errors
2. **Phase 2: `disassembly`, the first tool-specific parser.**
   - Work: `llvm-objdump` (`-d`, `--macho --disassemble` and its flags seen on
     live), the `otool -tV` dialect, and `function` reads.
   - Fixtures: committed synthetic dumps generated with `llvm-mc`/`clang` on
     a toy Mach-O. Never research binaries.
   - Success:
     - the token metric falls for disassembly targets
     - under 1.5 searches per disassembly target
     - budget exhaustion under 2%
     - zero schema-limit errors
3. **Phase 3: `symbols` and the rizin text dialect.**
   - Work: `nm`/`llvm-nm`/`rz-bin -s`, and rizin `pd`/`pdf` text into
     `disassembly`.
   - Success: under 2 searches per rizin target, and the token metric
     falls.
4. **Re-measure.** Rerun the evidence queries. Add a view only for a family
   that crosses about 1.5 searches per target, more than 5% budget
   exhaustion, or more than 1 MB p90 target size with at least 50 searches in
   the window. Candidates to watch: firmware tooling (high zero-match rate)
   and `git`.

## Implementation status

Phases 0–3 and generic fixes 0–6 are implemented together in one change,
except the remote-spill note in fix 0:

- `src/nebula/v3/output_views/` holds the registry, the index cache and the
  `json`, `disassembly` (llvm-objdump, otool -tV, rizin pd/pdf) and `symbols`
  (nm, nm -m, rz-bin -s) views.
- `ToolOutputService` in `tool_results.py` runs view queries and the generic
  fixes. The base64 decoding and the receipt views are in the evidence
  recorder in `tools.py`. Completed calls record `result_bytes` in their
  metadata.
- Small structured MCP results (pretty-printed within the 4 KiB inline budget,
  at most two previews per receipt) appear as `mcp_json` previews, and the
  receipt then suggests no follow-up search. A decoded base64 envelope is
  neither previewed nor advertised as a `json` view.
- Harness agents get the same `tool_output.search`/`read` descriptions as
  provider agents through the gateway catalog. Not yet checked with a live
  Codex or Claude harness turn.
- Focused tests are in `tests/v3/test_tool_output_views.py`. They were also
  run end to end on a staging Core with fake data and a fixture MCP server
  (base64 shell envelope, objdump listing, 115 KB JSON).

## Open questions

- Whether JSON results above 32 MiB are common enough to need a streaming
  parser.
- Whether harness shells (Codex `commandExecution`, Claude `Bash`) save artifacts that `tool_output.search` can reach. Their searches
  barely appear in the evidence, which suggests their output stays in the
  vendor transcript. If they do save artifacts, views apply unchanged.
- Whether a Ghidra MCP integration is wanted. It is out of scope here, and the
  evidence did not show demand.
