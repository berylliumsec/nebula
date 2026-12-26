# Nebula 3 local diagnostics

Nebula 3 writes privacy-preserving, structured diagnostics to local JSON-lines
files. Diagnostics are independent of project data, evidence, terminal audit
records, and execution output.

## Levels and preferences

The saved default is **Error**. Operators can select Critical, Error, Warning,
Info, or Debug globally and can override individual feature domains under
**Settings → Diagnostics**. Debug is the most verbose level; Nebula deliberately
has no payload-oriented Trace level.

Preferences use `nebula.diagnostics-settings/v1` and are written atomically to
`diagnostics-settings.json`. The native application stores that file in its
computed application-data directory beside `logs/`; standalone Core stores it
in the selected Core data directory. Invalid preferences fail closed to Error
and produce a diagnostics error. Native Core watches desktop preference writes,
so a level change does not require a restart.

Process-only overrides take precedence without changing saved preferences:

```console
nebula-core serve --diagnostics-level debug
NEBULA_DIAGNOSTICS_LEVEL=warning nebula-core serve
```

Administration is also available without starting the server:

```console
nebula-core diagnostics status
nebula-core diagnostics set-level info
nebula-core diagnostics set-level debug --feature terminal
nebula-core diagnostics reset-levels
nebula-core diagnostics export diagnostics.zip
```

## Record and correlation contract

Each line is one `nebula.diagnostic/v1` record with a UTC timestamp, monotonic
process sequence, level, feature, source, stable event code, safe message,
application version, and launch ID. Records add request, operation, parent
operation, error, project, run, execution, and session IDs when available.
Failure records can also carry a safe cause, stage, outcome, duration,
retryability, exception class/chain, and stack locations without local values.

The interface creates an operation ID for API actions. Core creates and returns
an `X-Request-ID`, preserves both IDs across streamed work, and gives supervised
background work a correlated child operation ID. Every Error or Critical record
has an `error_id`. The same ID appears in the feature file, `errors.log`, API or
stream error envelope, and the interface reference shown to the operator.

## Files and ownership

One file is maintained for each domain:

| File | Domain |
| --- | --- |
| `desktop.log` | Native lifecycle, sidecar, menus, updater, panic, and cleanup |
| `interface.log` | React lifecycle, routing, settings, dialogs, render and action failures |
| `api.log` | Authentication, REST, validation, static serving, WebSocket and SSE transport |
| `setup.log` | Scratch setup, runner discovery/selection, image preparation and readiness |
| `storage.log` | Database, migrations, transactions, artifacts, import, bundles and cleanup |
| `projects.log` | Projects, operator profiles, scope, inventory, correlations and CRUD |
| `terminal.log` | Human terminal/container/PTY lifecycle and connection summaries |
| `terminal-audit.log` | Shell framing, selective capture, spool recovery and audit integrity |
| `workspace.log` | Listing, preview, transfer, quotas, traversal rejection and cleanup |
| `notes.log` | Observation lifecycle, links, AI-draft decisions and revision conflicts |
| `capture.log` | Viewport capture, editor operations, lineage, encoding and immutable saves |
| `providers.log` | Provider discovery, health, capabilities, adapters, credentials and consent |
| `chat.log` | Conversation/message lifecycle, streaming, approvals and handoffs |
| `knowledge.log` | Parsing, ingestion, indexing, retrieval, citations and compaction |
| `harnesses.log` | Codex, Claude and Grok harness processes, protocols, sessions, MCP and cleanup |
| `butler.log` | Butler oversight, recovery, project and issue workers, quota checks and push dispatch |
| `missions.log` | Missions, tasks, attempts, budgets, approvals, retries and terminalization |
| `runtime.log` | Kali preparation, inventory, sessions, commands, processes and policy grants |
| `debugger.log` | Code debugger service lifecycle and operations |
| `sandbox.log` | Runners, images, containers, DNS/egress policy, limits and cleanup |
| `executions.log` | Reviewed preflight, execution stream summaries, results and generated drafts |
| `findings.log` | Finding lifecycle, validation, evidence, transitions and report assignment |
| `evidence.log` | Content addressing, provenance, lineage, integrity and sensitive acknowledgement |
| `reports.log` | Report lifecycle, sign-off, PDF rendering, artifacts and sensitive export |
| `diagnostics.log` | Logger settings, queues, rotation, pruning, viewer, export and health |
| `errors.log` | Exact aggregate copy of every Error and Critical record |

In a native launch, Tauri owns `desktop.log`, `interface.log`, and `errors.log`.
Core owns the remaining files and sends only complete, validated Error
and Critical frames over the supervised stderr channel for aggregation. In a
headless launch, Core owns every file. `nebula-core-startup.log` is a separate,
bounded emergency capture used before normal logging is ready.

Each project and API worker writes the same files in its own folder,
`runtime/workers/<worker>/logs`, beside the host's. The viewer, incident actions
and support bundle on the host read those folders too, and show each record's
worker. Because retired workers keep their folders, these reads are bounded:
recent failures read at most 16 MiB, newest files first; the file list covers
the 100 most recently failing workers; and a bundle takes at most about 64 MiB
of worker logs. `metadata.json` in the bundle counts what was left out. Protected detail of a
worker's failure can be revealed only when that worker saved it to the encrypted
vault, not when it kept the detail in its own memory.

Current files rotate at 5 MiB with two retained generations. Rotations older
than 14 days are removed, and the log directory is capped at 256 MiB. Files are
pre-created for the current user only. Error/Critical appends are synchronously
flushed; lower levels use a bounded queue. Queue pressure never drops an Error
and emits a rate-limited `diagnostics.records_dropped` failure.

## Privacy boundary

Metadata is recursively key-allowlisted before queueing and sanitized again on
export. Diagnostics never contain request headers or bodies, credentials,
tokens, prompts/responses, source code, commands/arguments, stdout/stderr,
terminal bytes, selected text, document contents, screenshots, evidence bytes,
SQL parameters, or sensitive filenames. Streams record lifecycle, counts,
durations, truncation and sequence gaps—not individual frames or deltas.
Python and dependency warnings pass through a message-free adapter that records
only their safe category; raw warning text and source paths are not copied into
diagnostics.

The diagnostics ZIP includes unredacted current/rotated logs, emergency startup
logs when present, build/platform metadata, active settings, logger health, and
a SHA-256 manifest. It excludes databases, workspaces, artifacts, evidence,
terminal audit results, provider configuration, and credentials. Nebula never
uploads it automatically.

## Operator workflow and health

Use **Settings → Diagnostics** to see live Core, Terminal-runtime, and diagnostic
storage checks before reviewing historical failures. A retained failure does not
mean that the subsystem is still unhealthy; only the **Current status** checks
describe present health. Failure cards lead with the affected subsystem and
operation, sanitized cause, retry classification, and a verified Nebula
destination. Event codes, exception chains, sanitized stack locations, metadata,
and correlation references remain available under **Technical details**.

Links containing `?diagnostic=err_...` or `?diagnostic=req_...` select, expand,
and focus the retained matching failure. If rotation has removed the record, the
viewer says that the reference is no longer present instead of showing unrelated
guidance. Settings, health, files, and failures load independently, so one
unavailable source does not hide the remaining local evidence.

The advanced section can configure logging detail, open the computed log
directory, or confirm and export a support bundle. The open-folder command reveals
only Nebula's computed directory; the webview cannot request an arbitrary path.
When Core is unavailable, the native viewer still reads desktop-owned errors.

`nebula-core doctor --json` and Settings → Diagnostics report logger
writability, active levels, disk use, last rotation, dropped-record count, and
degraded state. The authenticated `/api/v1/health` answer says only whether
diagnostics are degraded and whether this Core accepts browser events. If normal storage becomes unavailable, bounded errors go to the
emergency supervised sink, remain in memory for the viewer, and the interface
shows a persistent diagnostics-unavailable warning.

The authenticated API exposes settings, file inventory, recent errors,
browser event ingress, and local export at `/api/v1/diagnostics/*`. Browser
ingress is bounded and authenticated. A Core started with `nebula-core serve` or
`nebula-core ui` on a loopback address accepts it automatically. On any other
address Core refuses it unless `serve` was started with `--allow-remote
--allow-browser-diagnostics`; the interface then keeps its failures only in
bounded session memory.

## Local performance measurements

Core keeps lightweight performance telemetry in memory, independently of the
logging level. Ask Butler to inspect performance bottlenecks; its Settings API
discovery includes read-only `GET diagnostics/performance`. Developers can also
read the authenticated `GET /api/v1/diagnostics/performance` endpoint. It requires
the same Core authentication as other diagnostics and returns `Cache-Control:
private, no-store`. Settings → Diagnostics → Performance shows the slowest
operations and the recent slow list from this snapshot, with a refresh control;
it adds no setting.

### Chat turn time breakdown

Each chat answer's usage line expands into where its turn spent its time:
queued (waiting in Core's capacity queue, from queued to admitted), model,
tools (a harness turn's commands), approval, and Nebula — what is left of the
elapsed time: Core's own preparation, context assembly, saving and routing. A
direct-lane turn, such as a harness goal step, never queues; the time Core
spends preparing it before the harness starts is Nebula time. Parts are unions of intervals clipped to the
turn, so parallel tool calls count once and the parts add up to the elapsed
time. Core derives the split from records it already saves: the turn's queue
and admission times, each model response's work step (request start, recorded
end, and first output for a streamed answer), tool call start and completion,
approval request and decision, and harness activity events paired by item.
A routing response is not streamed, so first-token latency is measured only on
streamed answers. Answers from before this change, or without a durable turn,
keep their elapsed line only.

`GET /api/v1/chat/sessions/{session}/messages/{message}/timing` returns one
answer's `nebula.turn-timing/v1` breakdown. `GET
/api/v1/diagnostics/performance/turns?limit=50` summarizes the newest finished
turns (p50, p95, max and share per part) and is what the Performance view's
Chat turns table shows.

The `nebula.performance/v1` snapshot contains:

- `operations`, ranked by cumulative milliseconds: count, errors, cancellations,
  total, mean, maximum, and p50/p95 over the most recent 128 observations;
- `recent_slow`: the last 64 operations taking at least 250 ms, with request IDs
  and inclusive phase breakdowns for slow HTTP responses;
- fixed memory limits and an overflow counter when operation labels exceed the
  512-label budget (additional measurements go into `other`).

`http.response` measures dispatch through response readiness, including
serialization and gzip. Routes use templates, so project/chat IDs and query
strings are never recorded. SSE lifetime has its own `http.stream` counter and
does not populate the slow-operation list simply because a stream stays open.
`worker.queue` and `worker.run` separate the bounded read pool's queue wait from
its synchronous operation, naming the Python callable. `worker.entity_listing_wait`
measures admission for generic entity listings. `provider.capacity.*` and
`provider.host_load_wait` measure admission before a provider turn can run.

`db.execute.<kind>.<fingerprint>` measures DBAPI cursor execution, including lock
waits at that boundary. Fingerprints are hashes; SQL text, parameters, and result
rows are never stored. Slow database calls include a Core source location when
available. `db.session` includes session work and commit; `db.commit` includes
flush/commit. Session time can also include ORM materialization, connection-pool
wait, and application work; cursor timing alone cannot distinguish those.
`runtime.event_loop_lag` samples timer delay once per second to expose stalls
that affect multiple requests.

Reproduce the slow journey, read a snapshot, and compare operation counts/totals
with a preceding snapshot. Use the request ID to connect a slow response to its
SQL and worker phases and to ordinary diagnostic records. Durations are inclusive
and concurrent work can overlap, so summing rows does not give wall-clock time.
Percentiles describe a recent rolling sample, while totals cover this process's
lifetime. Data resets when Core restarts, is never uploaded, and incurs no
per-measurement disk or network I/O. Performance polling and support-bundle
generation are excluded from HTTP timing.

Live API diagnostics exports include the snapshot as `performance.json`, covered
by the ZIP's SHA-256 manifest. Offline `nebula-core diagnostics export` cannot
read another process's in-memory measurements. This instrumentation identifies
slow Core boundaries; provider generation, browser rendering, network transit,
and arbitrary Python function-level CPU work still require targeted profiling.

## Enforcement

`python scripts/audit_diagnostic_blind_spots.py` runs Python AST, TypeScript
compiler-API, and Rust source checks (`--python`, `--typescript` or `--rust`
selects one); `npm --prefix ui run audit:diagnostics` runs the TypeScript check
alone. A catch, Promise rejection handler, background task, or ignored Rust
result must log, rethrow, or carry a reviewed `diagnostic-expected:`
control-flow annotation. Nebula has no CI test workflows, so run the audit
locally when a change adds or alters failure paths.
