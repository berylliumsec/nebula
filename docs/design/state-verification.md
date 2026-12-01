# Verified execution states

Status: proposal, December 2026, revised after a review against `main`. It
extends [execution-recovery-lifecycle.md](execution-recovery-lifecycle.md) and
changes no state machine defined there.

## Problem

An active state such as `running`, `queued`, `routing` or `ready` is written when
work starts and is believed until something rewrites it. Nothing checks it
against what is actually happening. When the process that should rewrite it dies,
stalls or forgets, the state stays true on paper and false in fact:

| Claimed state | What was actually true |
|---|---|
| Goal `running` | No turn, no queued work, no working subagent and nothing scheduled, for hours |
| Deployment status: execution worker `ready` | The process was bound, but its project execution never finished activation and refused every read |
| Tool call `running` | Its chat turn had settled days earlier |
| Harness turn `interrupted` by startup recovery | It had just been created by the same worker |

The recovery lifecycle already states the invariant for goals: "a running goal
always has work or a reason". Today it is enforced only inside the project
worker:

- The chat schedule loop's recovery tick and `reconcile_idle_running_goals` run
  on the same event loop and SQL lane as the work they check. They are slowest
  exactly when a project is overloaded, and they run after the rest of that
  loop's recovery work.
- They need two consecutive passes that see the same state, and keep those
  observations in memory only, so every worker replacement restarts the wait.
- They skip any goal that holds an `execution_claim_id`, without checking that
  the claim still names live work (`chat.py` goal reconcile). A leaked claim makes
  a goal look running forever.
- Some of their outcomes are logged at warning level, which production does not
  record. Unexpected exceptions do reach the error log.

## Principle

A non-terminal state is a **claim**. Every claim names its **proof**. Proof is
something live that expires on its own unless it is renewed, or a durable record
that another component owns and settles. A claim without proof is a
**violation**, and every violation is either repaired or escalated. None is left
standing.

A violation needs positive evidence that the proof is missing. If the auditor
**cannot read** the proof (an RPC timeout, a busy worker), the result is
`unknown`, never `violation`. An unknown that persists is reported as such.

States that need no proof:

- **Settled:** `complete`, `failed`, `cancelled`, `denied`, `closed`, `expired`.
- **Owned by a person or an explicit record:** goal `paused` and `blocked`,
  `waiting_approval` with a pending approval, an `interrupted` turn that is
  `chat_turn_core_resume_pending` or awaiting Core recovery. These are checked
  only for the record they depend on.

## Sources of proof

The auditor reuses liveness Nebula already maintains. It adds no per-entity
heartbeat writes, which would load the serialized per-runtime SQL lane.

- **Owner lease.** The worker heartbeat runs every 5 s and renews the runtime row
  and every `project_ownership` row it owns in one pass, using the database clock
  (`runtime_coordination.py`, `LEASE_MS` 30 s, `LEASE_SAFETY_MS` 10 s). The
  auditor compares against the database clock too.
- **Durable runtime resources.** A provider turn writes an active
  `runtime_resources` row (`kind="provider_turn"`, `runtime_id`,
  `fencing_token`) when its stream starts, and closes it when it ends. The row
  is indexed by `(runtime_id, state)`. A provider turn is proven in SQL alone,
  with no call to the worker. Extending this row to harness chat turns, analysis
  turns and mission runs is the main enabling change, because it makes their
  proof durable as well.
- **Participant registry.** `runtime_project_handoff.handles()` already lists the
  live handles of every participant (`_HANDLES`, `_LIVE_SQL`). Where a claim is
  not yet backed by a durable resource row, the worker reports this registry
  through `execution.status/v1`, and the auditor uses it. It reports only live
  entries: `_active_provider_turns` also keeps finished turns for reconnecting
  viewers and turns parked for handoff, so it filters out `done` and
  `handoff_parked` entries.
- **Progress time.** The newest timestamp already written for that work. It
  only distinguishes "registered and progressing" from "registered and silent".
  A silent producer is escalated, never auto-repaired: a long command, a long
  reasoning stretch or a slow vendor call is legitimately silent.

## Proof for each claim

| Claim | Proof | Violation |
|---|---|---|
| Project execution active (worker process `ready`) | RPC `state == "ready"`; **or** `prepared` as a staged handoff or recovery target, or with `recovery_blockers` | `prepared` with `activation_started` past the activation bound, and none of those exemptions apply |
| Provider chat turn `routing` / `finalizing` | Active `provider_turn` runtime resource whose runtime has a live lease | No such row, or its runtime's lease expired |
| Harness chat turn `queued` / `running` | Active runtime resource (after it is extended), else a live registry entry | Neither |
| Chat turn `queued` | Its `provider_turn_queue` row or durable start command. The queue row's own 24 h lease is not liveness. | Neither, past the grace |
| Chat turn `waiting_approval` | A pending approval that references it | Approval resolved or missing |
| Chat turn `waiting_callback` | A pending callback, **or** a working subagent, timed wait or child question it waits on | None of these |
| Harness session `running` / `starting` / `waiting_approval` | A non-settled harness turn for that session | None |
| Tool call `running` | Its turn is non-settled and proven; **or** its `CommandExecution` / `NativeHookExecution` is still running (a background command can outlive its turn); **or**, for mission calls, its run is active | None |
| Goal `running` | A **proven** non-settled turn (a claim counts only if it names one); a queued turn or claimed follow-up; a working subagent; or a scheduled wake with a due time | None, past the grace |
| Subagent `running` | Its child turn proven, or a delivery pending | None |
| Agent run `planning` / `running` / `waiting_approval` / `cancelling` | Its mission task live (resource row or registry), or a scheduled wake | Neither |

### Not yet covered

Claim kinds still to map before the auditor covers them:

- **Execution records:** command and native-hook executions in `running`; tool
  calls in `proposed` / `approved`; active `runtime_resources` rows of other
  kinds; `provider_turn_queue` rows in `running`, which hold capacity.
- **Records left behind by settled turns:** pending approvals and questions on
  settled turns; follow-up queue items that are claimed but not linked.
- **Holds:** a project hold still holding past its grace.
- **Other live participants:** the browser, notebook and report states that
  `_LIVE_SQL` already lists.

## Proving that work stopped

- **Vendor processes.** Harness processes start in their own process group, and
  no PID or start time is recorded durably today. Record both on the runtime
  resource row when a vendor process starts. The auditor treats a process as
  orphaned only after the same dead-owner checks `runtime_orphan_recovery` uses:
  expired lease and not the same process. It never kills a live or retained
  worker's work. Effects follow the existing crash-recovery rules.
- **Startup recovery and its own turns.** Turns record an `execution_owner_id`
  today, but it is a random per-service ID, not the runtime and fencing token.
  Record the creating runtime ID and fencing token on each turn. Startup
  recovery then settles a turn only if it was created under an earlier fencing
  token **and** is not in the handoff's parked or admitted sets
  (`ProjectHandoffRow.admitted_turn_ids`). Handoff restore keeps earlier owners'
  parked turns on purpose.

## The auditor

- **Where it runs.** In the host supervisor, as its own task. It is not a slot in
  the handoff loop (0.5 s) or the process reconcile (5 s). It must keep working
  while a project worker is stalled, mid-activation or gone.
- **Reads.** One query per claim kind, plus at most one `execution.status/v1`
  call per live worker, with its own short timeout. A timeout makes that
  worker's registry-backed claims `unknown`.
- **Indexes.** Only chat turns and tool calls have indexed status columns today.
  Before the auditor covers goals, harness turns, harness sessions, subagents
  and agent runs, add projected status columns, or partial "open rows" indexes
  in the existing style. Never filter JSON payloads in the auditor.
- **Cadence.** Every 30 s. A pass must take a small fraction of that on the
  largest project. The observe-only phase measures this.
- **Durable observations.** A small table records each violation's claim kind,
  entity ID, the **proof inputs** seen, `first_seen_at` and evidence. Grace runs
  from `first_seen_at`, so restarts do not reset it. An observation clears only
  when its proof inputs change (a new turn, a released claim, a new resource
  row), **not** on any revision bump. A goal's revision changes on every usage
  charge and note, which would otherwise reset the grace forever.
- **No throttling.** The auditor never delays or rate-limits work. It reads, then
  repairs or escalates.

## Response to a violation

### Safe repairs

These run automatically and are recorded at error level with their evidence.

| Violation | Repair |
|---|---|
| Goal `running`, no proof, latest turn complete | Dispatch the continuation |
| Goal `running`, no proof, latest turn `failed` with a retry armed for that turn | Dispatch the retry |
| Goal `running` whose only "work" is a claim naming no proven turn | Release the leaked claim; the next pass then applies the rows above |
| Goal `running`, no proof, latest turn interrupted and not awaiting recovery | Pause with the reason and evidence |
| Harness session in an active state with no non-settled turn | Mark it `interrupted` |
| Process row `ready` while project execution is not active | Report the live execution state and reason in deployment status |
| Orphaned vendor process that passes the dead-owner checks | Kill its process group |

Every repair:

- runs as a command in the owning worker's control lane, not the FIFO work lane
  behind the backlog that caused the stall;
- carries the `expected_revision` it was decided on, and rechecks its proof when
  it runs, because a durable command can run later or on the next owner;
- checks project holds first, so a held project is never a "failed repair";
- waits while the owning worker is not active. The violation stays open and is
  escalated if it is still open past its bound.

### Not auto-repaired

Turns awaiting Core recovery and `running` tool calls without proof are never
auto-repaired:

- The recovery lifecycle leaves a ToolCall row unchanged on restart, and the
  ToolCall ledger has no "possibly applied" outcome.
- `_reconcile_settled_callback_tool_calls` already scans tool calls of settled
  turns. Make that scan cheap (an SQL filter instead of reloading each turn) and
  let the auditor only **observe** this class.

### Escalation to Butler

Everything else is escalated:

- violations without a safe repair (a worker stuck in activation, a silent
  producer, an unprovable tool call, an uncertain orphan);
- failed repairs, and repairs that left the same violation in place;
- `unknown` that persists past its bound;
- violations still open after their escalation bound.

Escalations enter Butler proactive recovery as signals, in its existing case
model. That model already treats goal stalls as a periodic signal, so the
auditor adds evidence instead of creating a second channel. A case Butler cannot
resolve becomes an operator "Needs you" request through
`operator_action_requests` (`create_request` / `find_duplicate` /
`close_request`), with one request per entity and claim, updated in place.

## Visibility

- **Activity markers:** conversation markers show "working" only for a proven
  claim. An `unknown` or unproven active claim shows a distinct marker, with the
  time it was last proven.
- **Deployment status:** shows each worker's live execution state and reason,
  and its counts of unproven and unknown claims, next to the process row.
- **Diagnostics:** the auditor exports per-kind counts (checked, proven, unknown,
  violation, repaired, escalated).

## Relationship to existing recovery

Startup recovery, the schedule loop's recovery tick and
`reconcile_idle_running_goals` stay as the fast path for a healthy worker. The
auditor is the independent backstop and the single owner of grace timing. When
it covers a claim kind, that kind's in-memory two-pass observation is retired in
favour of the auditor's durable observation, so they never disagree.

## Rollout

Each step is its own PR, with a focused regression test that reproduces the
false state on a synthetic Core.

1. **Proof plumbing:** runtime resource rows for harness turns and mission runs,
   with vendor PID and start time; a creating runtime ID and fencing token on
   turns; status projections or partial indexes for goals, harness turns,
   sessions, subagents and runs.
2. **Observe only:** the auditor computes proven / unknown / violation, records
   it, and repairs nothing. This measures pass cost and sets the grace and
   escalation bounds from production data.
3. **Visibility:** live execution state in deployment status; unproven markers
   in the UI.
4. **Safe repairs,** each behind a setting.
5. **Butler signals and operator requests.**
6. **Incarnation-aware startup recovery** and **cheap settled-tool-call
   reconciliation**, as separate fixes.

## Open questions

- **Grace and escalation bounds:** default values for each claim kind, measured
  in the observe-only phase.
- **Turns that are legitimately silent for a long time:** which progress signal
  separates a long command or reasoning stretch from a stall, if any. Until one
  exists, silence escalates and is never repaired.
- **RPC load:** whether the participant registry can be returned cheaply by
  `execution.status/v1`, or needs its own IDs-only call.
