# Host command queue

Status: proposed (2026-11-19). Replaces the per-session reservation and idle release
from #1216/#1217.

## Problem

Every Host command session reserved its full memory limit (2 GiB on live) for as long
as the chat kept it open. Idle chats filled the budget, and new sessions waited behind
them. #1216 releases idle sessions after 120 s, but capacity still follows chats, not
running work, and nothing shows the operator what is waiting or lets them stop it.

## Operator journey

An agent (chat, mission, harness) runs a Host command. When Core has room, the command
starts at once. When it does not, the command waits in one Core-wide queue. The operator
sees "Waiting for Host capacity · 3rd in line" on the tool call and can cancel it there.
In Settings › Compute, they see every running and queued Host command across projects,
set how many may run at once, and cancel any of them. The agent receives a normal result:
completed, failed, timed out, or "cancelled by the operator".

## Contract

| Invariant | Owner |
| --- | --- |
| Capacity is held only by running work: a command's reservation starts when it is admitted and ends when its group is empty. | Core DB (`memory_jobs`) |
| At most `host_command_limit` Host commands run at once across all projects and workers, and the memory they hold fits the budget. Processes left behind hold memory, not a place. | Core DB, admission transaction |
| A command holds less than its limit only while the runner enforces one kernel limit over all of them. | Runner `total_limit`, admission transaction |
| Admission is fair: the next command comes from the project with the fewest running Host commands, oldest first within a project. | Core DB, admission order |
| A queued command never blocks another owner, a session, or a worker. | Execution worker |
| Every queued or running command can be cancelled by the operator or by stopping its turn, and its result says so. | Core API → worker |
| A queued command whose worker died is removed from the queue within 30 s and never admitted. | Reconciler (heartbeat) |
| Queue state survives reload: position, wait time and status come from Core, not the browser. | Core API |

## Design

**Admission unit.** Each Host command, foreground or background, is one memory job
(`resource_kind=host_command`, id `command-<execution id>`) with its own protected
group. A Host session holds no reservation and is not closed for being idle; the
idle release from #1216/#1217 is removed. The one exception is a project handoff:
the source worker closes the project's idle Host sessions (no command in flight,
running, or holding a detached group) so they do not pin the project, and the
owner's next command opens a fresh session on the target worker.

**Queue.** Queued jobs stay in `memory_jobs` (state `queued`), shared by every worker.
One admission transaction (under the existing budget lock) admits a job only when
its place in fair order is within the free slots, and its starting memory fits
beside that of every command ahead of it. A command ahead that another worker owns
keeps its slot and memory free until that worker admits it, so no worker waits for
another's poll. Each worker has one dispatcher for all of its waiting commands: one
read places them, one write admits as many as may start and is their heartbeat
(every 5 s). It acts at once when a command joins or ends in its process, and polls
every 0.5 s for other workers' changes.

**Memory held.** A command is charged 512 MiB at admission (`start_charge_bytes` in
its labels), then its last sampled use once that is higher. An unknown, stale (30 s)
or changing use counts as the full limit. Usage is sampled every 0.7 s and saved when
it moves by 32 MiB or after 10 s, because each save takes the budget lock. Without the
runner's total limit a command is charged in full.

**Why.** With every command charged its full limit, a 32 GiB budget admitted eight
4 GiB commands whose real use was a median 1.5 GiB together, and agents queued behind
idle memory. Measured on a test Core with production-shaped commands and 100 agents:
17 commands a minute before, 114 after.

**Limit setting.** `host_command_limit` joins the memory budget policy: "Host commands
running at once", 1–64, default 8. It is saved through the existing memory-budget
revision flow and is discoverable in the settings assistant.

**Waiting.** A queued command has no fixed wait limit; it waits until admitted,
cancelled, or its turn stops. Its command timeout starts at admission. (Open question:
a 30-minute safety limit.)

**Command lifecycle.** `CommandExecution.status` gains `queued`:
`queued → running → completed | failed | timed_out | cancelled | interrupted`.
A foreground command returns when its main process exits. If it left detached
processes (`nohup`, `setsid`, `&`), its group stays charged and listed as "detached", without a slot,
until those exit, the operator cancels it, or they become leftover (below).

**Leftover processes.** A process is *leftover* when the shell of the command that
started it has exited, so `process_io` reports that command terminal and nothing in
Nebula can address the process, and the chat turn that ran the command has ended
(complete, failed, cancelled, interrupted, or deleted). Core kills leftovers: in a
protected group with `cgroup.kill` (the group's settle loop checks the turn every
2 s), and on the unmanaged Host path by the `NEBULA_PROCESS_OWNER` marker every
command's processes inherit (`process_reaping.py`). Each reap records the
`runtime.host_leftovers_reaped` diagnostic with the count (the runner's
`process_count`; unknown from older runners) and a `leftover_processes` note on the
command execution and its tool call. Not leftover:

- a background command (`background=true`) whose own shell still runs: it is
  addressable through `process_io` and keeps its timeout;
- anything while the turn that ran it is still running, waiting for approval or
  waiting for a background callback;
- commands without a chat turn (missions, the automation API): their leftovers stay
  until the automation session closes, as before.

Work a later turn must reach (a server, a long scan a goal polls) runs as a
background command; `run_command`'s description tells agents so. On the unmanaged
path, a process that clears or rewrites its environment (`env -i`, `sudo`,
`systemd-run`, `at`, `docker`) is not found; only the protected group contains it.
On Core start, marked processes whose launching worker has ended and whose command
is in this Core's store are killed, so a crash or eviction no longer orphans
unmanaged Host commands. Harness CLIs (Codex app-server, Grok ACP) run in their own
process group with the same marker, and closing one stops its whole process tree
(TERM, then KILL after 3 s).

**Cancel.** `POST /host-commands/{execution_id}/cancel`. A queued command is removed
before it starts; a running one has its group killed (`cgroup.kill`). Stopping the
chat response cancels its queued and foreground commands as today.

**Visibility.**
- Tool card (ActivityLedger): queued state "Waiting for Host capacity · N in line" with
  a cancel icon; running shows a cancel icon too.
- Settings › Compute › Host commands: the limit, then Running and Queued lists with
  project, chat, command, elapsed or waited time, memory, and a cancel icon per row.
- `GET /host-commands` returns running, detached and queued commands with positions;
  the page refreshes like the memory settings (poll + focus + change event).

**Recovery.** A queued row whose heartbeat is older than 30 s is cancelled by the
reconciler and skipped by admission. A running command whose worker died is settled
by the existing dead-owner recovery, which kills its group first.

## Lifecycle coverage

| Step | Applies | Notes |
| --- | --- | --- |
| Create/start | Yes | Immediate when there is room. |
| Queue | Yes | Position and wait time on the card and in Settings. |
| Interrupt/cancel | Yes | Card, Settings, Stop response. |
| Reload/reconnect | Yes | All state is read from Core. |
| Core restart / deploy | Yes | Queued rows of an evicted worker are reaped; running groups are killed and settled as interrupted. |
| Delete project | Yes | Cancels its queued and running commands. |

## Out of scope

SSH and Docker commands (other runners), per-command memory sizes, and reordering
the queue by hand.
