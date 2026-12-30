# Butler monitors

Status: built (2026-12-13). Mockup: Nebula Figma file, page "Butler monitors".

An operator asks Butler, in a Butler thread, to keep an eye on work and act
when something is true: "watch this goal until it writes a report, then send
it for review", "make sure this goal covers every region before it
closes", "keep me posted on this goal". A **monitor** is that standing
instruction. Core keeps it, wakes the Butler thread when the watched work
changes, and Butler decides each time whether the instruction is done.

The UI calls these *monitors*, not *watches*: "Watch" already names the
default Butler oversight authority level (`butler-oversight-ui.md`).

## Contract

| Journey step | Observable invariant | State authority |
| --- | --- | --- |
| Create from the composer | Pick a goal (or a whole project) from the thread's project and its sub-projects, write the instruction, choose "until done" or "until the goal ends"; the chip appears only after Core saves it | Core `ButlerMonitor` row |
| Create by asking | "Watch X until …" makes the same row through `butler.monitor.create`; Butler resolves the goal by name and asks only when ambiguous | Core row; Butler's tool call |
| Watched work changes | The thread wakes without operator input and shows one monitor card listing the new activity | Core event stream + `ChatQueue` |
| Butler checks | Every wake ends with a verdict per monitor: `continue` or `done`; a `continue` with nothing to tell the operator collapses to one line | Core row (cursor, last verdict) |
| Criteria met | Butler acts, the monitor becomes `done`, and the chip disappears | Core row |
| Goal ends first | One final wake; an unmet monitor ends as `target_ended` with Butler's note | Core row |
| Cancel or edit | From the chip popover or by asking Butler; the change shows only after Core reloads it | Core row revision |
| Hold, deploy, reload, reconnect | A held project or a deploy handoff delays the wake; no activity is lost and the chip survives reload | Core row + cursor |

## Model

`ButlerMonitor` (project-scoped to the Butler thread's project):

- `butler_session_id`: the root Butler thread it wakes.
- `target`: `{kind: "goal", project_id, goal_id}` or
  `{kind: "project", project_id}` (any goal in that project). Targets are
  limited to the thread's project and its sub-projects
  (`parent_engagement_id` descendants).
- `target_subagent_id` (optional, on a goal target): narrows the monitor to one
  of that goal's subagents. It wakes when that subagent's round ends with its
  goal met, blocked or not met, never on the main goal's own activity, and it
  ends when the goal is met. `wake_on` does not apply to it. Without such a
  monitor a subagent's outcome goes only to its main agent; with one the main
  agent still gets the report and Butler is told as well.
- `instruction`: the operator's words, kept verbatim. It holds both the
  condition and what to do, and may be open-ended ("keep me updated").
- `until`: `done` (Butler decides the instruction is complete) or
  `target_ends` (ongoing updates; ends with the goal or on cancel).
- `status`: `active`, `done`, `target_ended`, `cancelled`.
- `seen_through`: goal writes up to this instant have been offered to Butler.
- `history`: a bounded list of verdicts and notes, so a later wake knows what
  Butler already said or did.
- `created_by`: operator (UI) or the Butler turn and the operator message it
  answered. That message is the authorization for the monitor's actions.

No expiry by default: a monitor runs until it is done, its target ends, or
the operator cancels it.

## What wakes a monitor

Instructions are free-form, so a monitor does not subscribe to chosen event
types. It wakes on any **goal activity** in its target: a goal turn ending,
a Work check-in, a status change (blocked, completed, cancelled, resumed), a
plan change, a report or artifact written, a subagent report, an operator
action request. Individual tool calls do not wake it; Butler reads the goal's
transcript when an instruction needs that detail ("make sure it covers
every region").

Delivery uses the existing durable follow-up queue (`chat_queue.py`):

- One pending wake per Butler thread. Activity that arrives before Butler's
  turn starts, or while a turn runs, joins that wake; one turn handles every
  monitor of the thread that has new activity. This removes duplicates; it is
  not a rate limit (`.codex/rules/no-throttling.md`).
- The wake message is Core's (`metadata.kind == "butler_monitor_wake"`),
  rendered as a card, never as operator text.
- A Butler mode thread wakes on Butler's current runtime, as the operator's own
  sends in that thread do. When the operator has moved Butler to another
  account or model since the thread's last turn, Core first switches the
  thread with the Assistant settings writer. A busy thread switches when it is
  idle and is woken on the next pass. A runtime the thread cannot take is
  recorded as `butler.monitor.thread_runtime_follow_failed`, and the wake runs
  on the thread's own runtime.
- Matching runs every 15 seconds on the worker that owns the thread, beside
  chat schedules, and reads only goals written since the monitor's cursor.
  Butler mode threads live in Butler's home project, whose worker may read any
  project's committed rows, so they can watch sub-projects. An older
  project-local Butler chat can watch only its own project.

## Butler's turn

The wake gives Butler, per monitor: the instruction, its history, the new
activity since the cursor, and a fresh goal snapshot. Butler ends with
`butler.monitor.resolve(monitor_id, verdict, note)`:

- `continue`: the cursor advances; the monitor stays active.
- `done`: the monitor ends (only for `until: done`).
- A wake that settles (its queue item completes or is removed) without a
  verdict counts as `continue`: the cursor advances and the history records
  `no_verdict`, so the same activity is never offered forever. A wake a deploy
  interrupts settles the same way; per Core's crash-recovery policy Butler may
  repeat an action and sees its own history to avoid that.

Butler also holds its own deferred steps here. A Butler reply ends its turn,
and Core runs nothing a reply only promises. So Butler does every step it can
before replying. A step that must wait for a goal event ("request the review
once the export is committed") goes into a monitor: Butler adds it to the thread's
monitor on that goal, or creates one with `until: done`, and names that monitor.
The wake then tells Butler to take any such step whose condition is met
(`FOLLOW_THROUGH_GUIDANCE` in `butler_instructions.py`, `WAKE_INSTRUCTIONS`).

Guidance alone did not hold. On the first live turn after it shipped, Butler
again ended with a promise to rerun a review once a goal result landed, and
did not touch its monitor. So Core also checks every saved Butler reply that
is not a goal's or a recovery case's (`follow_through`, called from the
provider and harness completion paths). A reply with a sentence that promises
a step gets one Core-queued **follow-through check**. Such a sentence is a
first-person future ("I'll", "I will", "I'm going to") or a "Next:" line;
promises only to report back ("I'll tell you…") are left out, because the
monitor already does that. The check names the steps. It asks Butler to take
each step now, or to hold it in a monitor, then to reply in one line. It uses
the monitor wake's queue key prefix and card (`promises` in the packet), so it
never pauses the operator's queue and never shows as operator text. Core skips
the check when the operator has spoken since the reply. A reply to a check is
never checked again: one check per promising reply, which also prevents loops.

A wake runs with the knowledge choice of the thread's newest turn
(`ScheduledTurnSettings.include_knowledge`). In a harness thread, the knowledge
tools are part of the native instruction channel. A wake that switched them off
made Core replace the thread's vendor session at every switch between operator
turns and wakes. The new session got only a prose handoff of recent messages.

Actions run with Butler's normal authority in that thread. Steering a goal
needs the project's Steer grant; anything that needs approval still asks.

Butler tools: `butler.monitor.create`, `.list`, `.update`, `.cancel`,
`.resolve`. `BUTLER.md` guidance tells Butler to keep `continue` replies
short when there is nothing new for the operator.

`nebula.monitors.create` requires `goal_id` or `project_id`. A project monitor
wakes its thread on every goal in that project, so two threads that each meant
to watch one goal would wake each other; Butler gives `project_id` only when the
operator asked for every goal. `goal_id` also accepts the goal chat's
conversation id, which is what the "About the chat" preamble gives Butler.

A goal's activity wakes only the threads that monitor that goal. A project
monitor skips any goal that an active goal monitor in another thread watches:
it records the goal's marks without waking, so its thread stays quiet while
that thread holds the goal, and it resumes from the current state once that
monitor ends. A goal no other thread monitors still wakes the project monitor.

## Lifecycle

- Thread archived: its monitors are cancelled. Thread deleted: they are deleted
  with it. An open goal card rereads which threads monitor its goal at once, so its
  **Monitored** badge and "is monitoring" note go too; the badge stays while
  another thread still monitors the goal.
- Cancelled (by the operator or Butler): a check still queued for it is withdrawn,
  so it cannot wake Butler again. A check another active monitor of the thread
  also waits on stays queued; a check that has started finishes. A pass that
  read the monitor before the stop withdraws the check it queued.
- Goal deleted, or project archived: monitor ends `target_ended`.
- Project hold: no wake starts (the queue already respects holds); the
  cursor keeps the activity for one wake after release.
- Deploy handoff: monitors are rows and cursors; nothing lives in a worker.

## UI

- Composer `+` menu: **Monitor a goal** → goal picker grouped by project and
  sub-project (plus "Any goal in this project") → instruction field →
  `Until done` / `Until the goal ends`.
- Above the composer: an icon chip with the active monitor count; its popover
  lists each monitor (target, instruction, last checked, last note) with
  cancel and edit.
- Transcript: a monitor card for each wake; Butler's `continue` with nothing
  new collapses to one line; a finished monitor shows a closing row.

## Also in this change

- Settings assistant: destination and action discovery for monitors
  (`ui/src/settingsCatalog.ts`, `nebula-settings-assistant.md`), product
  knowledge index regenerated.
- Tests: matcher (activity in target and sub-project → one wake), merged wake
  across several monitors, resolve `continue` / `done` / missing verdict,
  target ends, hold then release; real-Core Playwright for create, wake card,
  cancel, reload.

## Timer and goal badge

Each monitor shows how long it has watched, from its saved `created_at` to now
or to `ended_at`, formatted "42m", "3h 12m", then "2d 4h" and ticked once a
minute. The thread chip shows it (the longest when several run), each list
entry shows "Watching for" and its start, and ended monitors keep their total.
`GET /chat/sessions/{goal chat}/monitored-by` lists the active monitors on a
goal (or on its whole project) with each holding thread's title, read in the
goal's project; the Butler mode goal card shows **Monitored · <time>** and opens
the first thread. Monitors held in Butler's home project are not listed there.

## Runtime tools

Butler's provider and harness instructions name `nebula.monitors.targets` and
`nebula.monitors.create` for watching a Nebula goal or project over time, so a
request to "monitor" a goal starts a Nebula monitor that Core keeps across turns
and restarts. Runtime tools are unchanged.

## Wake events

A monitor wakes its thread on events, not on every goal update: a running goal
updates itself every turn (usage, elapsed time, turn list), which woke Butler
about once per goal turn. Each monitor keeps `goal_marks`, per goal the fields
below as last offered to Butler, and the pass compares them with the goal now.
`wake_on` chooses which count:

| Event | Compared |
|---|---|
| `status` | goal status (a new goal in a watched project counts as started; without `status`, only what the new goal already did counts) |
| `step` | `active_plan_index` |
| `blocked` | `blocked_reason` |
| `completion` | completion summary present; an agent's completion starts to await closure review (`awaiting_completion_review`). The `completion_requires_review` setting is no event |
| `evidence` | number of completion evidence entries |
| `subgoals` | number of child goal chats, and how many of their goals completed or were cancelled. A child's end writes only the child, so the pass also reads the target's ended children |
| `stalled` | `consecutive_stalls` reaching 3; a resume that resets it is no event |
| `needs_you` | the goal chat's latest turn starts to wait for an approval or answer, once per request. A harness turn waits without writing its goal, so the pass also reads the target's waiting turns; an answer is no event |
| `quiet_subagent` | a bulk-tier subagent of the goal reached the Goal models bulk check-in (tool calls without a report or `message_parent`); monitors watching `stalled` wake for it too. The subagent keeps running |
| `replies` | the latest goal reply (opt-in; at most every `reply_interval_minutes`, 10 to 1440) |

The default is every event except `replies`. Changes to fields not chosen are
recorded without a wake. A reply held back by the interval keeps its old mark,
and `seen_through` does not advance, so it is offered once due. The wake packet
lists each goal's events. Marks saved before a field was added lack it, and that
alone is no event. The operator chooses events in the create forms and
edits them on a monitor; Butler uses `wake_on` on `nebula.monitors.create` and
`nebula.monitors.update`.

## Checks never pause the operator's queue

A wake's queue key starts with `butler-monitor-wake:`. When the queue would put
such an item to review (dispatch failed, its turn failed, a restart), it is
cancelled with `dispatch_failed` instead and the queue is not paused. The pass
then offers the same activity again (its marks are kept), up to three
consecutive failures, after which it moves past that activity and notes it. A
stopped or failed earlier turn does not hold a monitor check for review. The
wake key hashes the monitors, their counts and the offered marks, so two passes
over the same state (old and new workers during a deploy) queue one wake.

## Messages from goals

A goal or chat that messages an idle Butler conversation (`agent.send`) may be
waiting for the answer. `wake_for_message` queues one turn there per message,
with the monitor wake's queue key prefix and card (`agent_message` in the
packet). The packet carries the message itself, because the unread inbox is
delivered oldest first and a backlog would keep the new message from Butler. The
turn is queued for a working Butler too, because its turn may already be past its
last inbox read; the queue drops it unrun once any turn has received the message. See
[agent messaging](agent-messaging.md).
