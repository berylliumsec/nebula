# Nebula system architecture

This source-level map shows Nebula 3's major runtime boundaries and available
connections. Optional paths appear even when they are disabled in a particular
installation.

![Nebula architecture showing clients, the Core control plane, state stores, and connected systems](images/nebula-system-architecture.svg)

[Open the full-size SVG](images/nebula-system-architecture.svg).

## Reading the map

- **Core has one control plane with separate runtime processes.** A stable
  supervisor owns ingress and replaceable API workers. Each admitted project
  has an execution worker for its chats, goals, missions and tools; this is not
  one worker per assistant. Workers are admitted on demand. Butler can guide a
  main agent through Core; the parent coordinates its subagents.
- **The stores have different roles.** The Core SQL database (SQLite or
  PostgreSQL) holds durable records, including Butler memory and linked memory
  cards. A single-process Core keeps Butler memory in its own
  `butler-memory.sqlite3`, which the supervisor imports once. Artifact files hold
  immutable bytes, project workspaces hold working files, and Chroma holds
  rebuildable search indexes. Core resolves credentials from the host's vault,
  environment, or process session.
- **Execution leaves Core through selected boundaries.** Provider requests,
  vendor harnesses, and MCP servers use configured endpoints. Docker or Podman
  runs container work; Host mode requires explicit authorization. The desktop
  Project Browser and Core-managed Chromium are distinct paths to targets.
  Container egress may use optional OpenVPN.
- **Other paths are conditional.** Storage senders post authenticated events
  into Core. Butler Voice uses Core for session setup and direct client-to-OpenAI
  WebRTC audio. Butler push alerts go from one dispatcher per install to Apple
  Push Notification service. Mercury is a separate optional control
  project, not a Core RPC.
- **Releases roll per project.** In supervisor mode a deployment replaces the
  supervisor and API, then hands each project to the new execution version at a
  safe boundary. A whole-Core stop uses Core-enforced project holds instead. See
  [rolling Core releases](design/rolling-core-releases.md) and
  [project holds](design/project-holds.md).

## Source map

| Boundary | Implementation and contract |
| --- | --- |
| Clients and Core API | [Tauri Core connection](../ui/src-tauri/src/core_connection.rs), [iPhone shell](../ios/README.md), [Core API](../src/nebula/v3/api.py) |
| Butler and agent coordination | [Butler oversight](../src/nebula/v3/butler_oversight.py), [authority](../src/nebula/v3/butler_authority.py), [work actions](../src/nebula/v3/control_assistant_work.py), [goals](../src/nebula/v3/chat_goals.py), [subagents](../src/nebula/v3/chat_subagents.py), [push alerts](../src/nebula/v3/push_notifications.py) |
| Provider, harness, and mission paths | [Chat](../src/nebula/v3/chat.py), [providers](../src/nebula/v3/providers.py), [harnesses](../src/nebula/v3/harnesses.py), [missions](../src/nebula/v3/missions.py) |
| Tool and browser boundaries | [Automation runtime](../src/nebula/v3/automation_runtime.py), [container runner](../src/nebula/v3/sandbox.py), [MCP](../src/nebula/v3/mcp.py), [managed browser](../src/nebula/v3/browser_host.py), [desktop browser proxy](../ui/src-tauri/src/browser_proxy.rs), [Project Browser contract](SECURITY-BROWSER-CONTRACT.md) |
| Authoritative and derived state | [Core data setup](../src/nebula/v3/cli.py), [SQL database](../src/nebula/v3/database.py), [Butler memory](../src/nebula/v3/butler_memory.py), [linked memory](../src/nebula/v3/linked_memory.py), [artifacts](../src/nebula/v3/artifacts.py), [workspaces](../src/nebula/v3/workspace.py), [Chroma index](../src/nebula/v3/knowledge_index.py), [credentials](../src/nebula/v3/credentials.py) |
| Knowledge, evidence, and reports | [Knowledge](../src/nebula/v3/knowledge.py), [evidence](../src/nebula/v3/evidence.py), [reporting](../src/nebula/v3/reporting.py) |
| Runtime processes and deployment | [Supervisor](../src/nebula/v3/supervisor.py), [execution worker](../src/nebula/v3/execution_worker.py), [project handoff](../src/nebula/v3/runtime_project_handoff.py), [project holds](../src/nebula/v3/project_holds.py) |
| Optional integrations | [Storage event contract](storage-integrations.md), [voice session](../src/nebula/v3/live_voice.py), [Nebula overview](../README.md) |

## Automatic project runtime recovery

The supervisor checks expired project owners independently of API health. An
expired lease alone is not proof of process death: recovery requires the exact
original process incarnation to be absent in its verified launch namespace.
Live, unreachable or uncomparable processes retain their authority and resources.

Restarting or replacing a container that runs Core gives it a new process
namespace, where recorded PIDs mean nothing. Each worker therefore holds a file
lock under `runtime/alive` until it exits. Core adopts the new namespace, and
recovers the projects, only when every recorded worker's lock is released and
its lease has lapsed. Workers started by releases before 3.0.84 hold no lock;
restart the host once to recover from those.

A retained release is read and checked in full once per host boot. Later checks
compare each file's identity and change time with that result
(`runtime/releases-verified`), so any changed file is read again.

For a positively dead owner, Core records interrupted provider responses, clears
their stale claims, parks provider admissions and commits stream-end markers.
Provider/background capacity is released only for the exact dead incarnation
and provider admission token; tool and CPU reservations retain their own evidence.
Already paused or blocked goals retain their holds. Unknown tool or hook effects
remain in their original ledgers and require operator review; recovery never
declares those effects successful or automatically replays them. Harness goal
claims held by the dead owner are released, so the new worker's harness startup
interrupts those turns and pauses their goals as after any restart; a resumed
goal may repeat a step whose effect was never recorded. Durable requests the dead
owner was running, and earlier uncertain ones, fail without retry and answer
their clients. Other pinned resources continue to hold admission until their
own outcomes are reconciled. An approval decision whose harness adapter handoff
was in flight is recorded as an unknown delivery and never sent again; it no
longer holds recovery, but the project's idle retirement, handoff and shutdown
wait until the operator records its outcome (`delivered` or `discarded`) with
`POST /api/v1/approvals/{id}/adapter-delivery` or Butler's
`nebula.work.resolve_delivery`. The approval revision fences that write, an
audit event records who settled it, and nothing is replayed.

Durable, source-fence-specific deployment operations prepare a replacement of the
operator-selected execution target and transfer ownership through checkpoint
restoration and verification. With no target selected, the replacement uses the
installed release, or the source version when a deployment promoted the API or the
installed release cannot take a worker. Lost operation responses do not authorize another process launch.
The host retains recovery receipts across restarts, applies diagnostic backoff,
and never stops recovering a project: each recovery within 30 minutes of earlier
ones waits longer (15 s doubling, capped at 5 minutes), and the project reads as
held with the next retry time instead of crash-looping. A restoration target that
fails cleanly before activation relinquishes its grant and exits, so recovery
restores the project on a fresh target. Any execution process whose project
failed (a first start, a restoration, or after a control it ran while held)
exits unless it is quiescing, relinquishing or closing, so a live failed owner
never keeps renewing its lease. A prepared recovery target that ended before it
took the project is replaced by a fresh preparation under its own operation
identity, and a preparation left uncertain by a dead host settles from its
spawn checkpoint and process row instead of waiting for manual reconciliation.
Checkpoint hashing has no total-record ceiling: entity, provider admission and
tool-manifest references stream in batches of 10,000 from one SQL statement
snapshot. The compact v1 digest remains unchanged, including optional manifest
inventories. Large projects do not require loading all records into Core memory.
Host/API health can remain healthy while a project is recovering or needs review;
read deployment status and saved recovery evidence before claiming success.
