# Recoverable refusals

A tool, CLI or project hook sometimes refuses a goal's work because of a defect
in its own tooling, not because the work is wrong. Retrying the same call keeps
failing, so Core used to end the turn on repeated hook denials, block the goal
after repeated stalls, or accept the agent's own block. A tool can now declare
such a refusal **recoverable** and name its remedy. When the project enables the
feature, Core keeps the goal running and gives the agent the remedy instead.

The feature is off by default. Without it, or when anything about a signal is
invalid, Core behaves exactly as before.

## Signal (schema v1)

A recoverable refusal is one JSON object:

```json
{
  "schema": "nebula.recoverable_refusal.v1",
  "gate": "<gate id>",
  "scope": "<scope>",
  "unit": "<unit>",
  "class": "process",
  "remedy": {
    "kind": "<kind>",
    "open": "<command that opens the remedy>",
    "continue": "<action to continue with afterwards>"
  },
  "covered_by": "<id of a record that already covers it, or null>"
}
```

A tool returns it in its structured result (anywhere in the result object). A
hook or CLI prints it on stderr as one line:

```text
NEBULA_RECOVERABLE_REFUSAL {"schema":"nebula.recoverable_refusal.v1",...}
```

Parsing is strict: every key is required (`covered_by` may be `null`), no other
key is allowed, `class` must be `process`, and every value must have its exact
type. Anything else is ignored.


## A claim, not evidence

Core reads signals only from tool results and hook output that Core itself
recorded for a goal turn. It never reads them from assistant messages or from
the arguments the model wrote for a call. That is not proof: a command the
model runs can print the marker line, and captured hook output can echo text
the model wrote. So enabling the feature **requires** both a `scope` and a
`verifier`. The verifier must check a record the tool wrote itself (for
example, a refusal log entry with a matching gate and unit), never the signal
text alone. A setting that enables the feature without both is invalid, and an
invalid setting keeps the feature off.

A signal counts only when its `scope` equals the project's configured scope and
the verifier exits 0 within its timeout. The verifier receives the configured
scope, never the one the signal claims. A non-zero exit means the refusal no
longer stands. A verifier that fails to start or times out counts for nothing
either way; Core behaves as it would without the signal.

Verification is not cached. Core verifies a signal when it captures it (which
decides the hook-denial path), and again right before each stall or self-block
decision. A pass is never reused for a later decision.

Placeholders are filled in one pass, so placeholder text inside a value (for
example a unit named `x-{scope}`) is never expanded again. The verifier's argv
and stdin carry the same signal JSON.

## What Core does with a counted signal

Core stores each counted signal on the turn's tool step
(`recoverable_refusals`) and on the goal (`metadata.recoverable_refusal`: one
entry per gate and unit, with the signal, first and last time seen, repeats,
turns and origin).

- **Tool result.** Core adds `core_recoverable_refusal` to the result the model
  reads next: `continue: true` and the remedy as an instruction.
- **Repeated hook denials.** A hook denial that carries a counted signal does
  not count toward the repeated-denial stop, so the turn continues and the
  model reads the remedy.
- **Stalls.** When the model stops answering in a goal turn that carries a
  counted signal, Core does not block the goal. It resets
  `consecutive_stalls`, adds the remedy to the goal as a guidance change from
  `core`, and ends the turn on the remedy text, so the goal continues with its
  next turn.
- **Self-block.** While one of the goal's latest turns
  (`self_block_lookback_turns`) carries a counted signal, Core refuses the
  agent's own `goal.block` and returns the remedy. The goal keeps running.
  A block that waits on an operator or physical action (an operator request
  with `block_goal`) is never refused, and neither are operator and supervisor
  blocks.
- **Repeat limit.** The same gate and unit seen more than `repeat_limit` times
  without progress no longer keeps the goal running: Core adds no remedy, hook
  denials count again, and a stall blocks the goal with the reason
  `recoverable refusal not acted on: <gate>`.

## Progress

Only real progress on the same gate and unit resets its count and removes the
goal's entry:

- the verifier now rejects the signal (the refusal no longer stands);
- the `source` ran successfully and no longer lists it;
- a verified tool result for the same gate and unit reports the remedy
  applied (`covered_by` set).

A generic successful call, such as listing files between two refusals, is
never progress. A refusal that keeps coming back reaches the repeat limit.

## Pulled signals (`source`)

Many refusals happen inside commands an agent harness runs in its own shell,
where Core never sees the output. A project can name a `source` command that
lists the refusals its own tooling recorded, newest first. Core asks it only at
a decision point, and only when no captured signal applies:

- a stall that would block the goal (`{since}` is the start of the turn);
- the agent's own goal block (`{since}` is the start of the oldest of the
  last `self_block_lookback_turns` turns);
- repeated denials by one project hook that would stop the turn (`{since}` is
  the start of the turn).

The command runs without a shell, with `{scope}`, `{goal_id}` and `{since}`
(ISO 8601 UTC, for example `2026-01-01T00:00:00Z`) filled in, and must print a
JSON array of v1 signals on stdout. Core parses each element strictly, keeps
only signals whose `scope` equals the configured `scope`, and runs the
`verifier` on them in order, right then, stopping at the first pass. One
verified signal is enough to take the no-block path. A failed or timed out
command, output over the cap, output that is not a JSON array, or no verified
signal means today's behaviour.

A pulled signal is counted on the goal like a captured one, keyed by gate and
unit, with `origin: "source"`. It is asked for again, and counted again, at
each decision, so a refusal that keeps coming back reaches `repeat_limit` and
the normal block. For a hook-denial stop, the remedy reaches the agent as a
guidance change on the goal.

## Limits

- Every command runs without a shell and gets only `PATH`, `HOME` and `LANG`
  from Core's environment.
- One command may take `verifier_timeout_seconds`; all commands in one decision
  together may take `decision_budget_seconds`. When the budget runs out, the
  decision ends with what it has.
- One decision verifies at most 10 signals, newest first, and stops at the
  first pass.
- Output is read as it arrives; the source is killed once its stdout passes
  1 MB, and the verifier once its stdout passes 4 KB.
- A command is killed and reaped whenever Core stops waiting for it, including
  when the decision itself is cancelled.

## Supervisor visibility

Core appends a project event `goal.recoverable_refusal` with the gate, scope,
unit, remedy and `covered_by`, the stage, `captured` (first sighting in a
tool result), `pulled` (first sighting from `source`), `not_acted_on` (the
repeat limit was passed) or `self_block_refused`, and the `origin`: `capture`
when Core recorded the signal itself, `source` when it was pulled. Butler
takes the event up immediately and can open the remedy on the goal's behalf.
Butler's goal hygiene does not auto-resume a goal blocked as
`recoverable refusal not acted on`, and its stuck-turn recovery does not stop
a turn whose goal saw a refusal under the repeat limit within its stuck
threshold, while the feature is on.

## Settings

Set `recoverable_refusal` in a project's metadata. Only the project enables the
feature and names its commands. A conversation's metadata may only make it
stricter: it may lower `repeat_limit`, `self_block_lookback_turns` and
`verifier_timeout_seconds`, and turn `refuse_self_block` off. Anything else a
conversation sets is ignored.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Turn the feature on. Requires `scope` and `verifier`. |
| `scope` | none | Required. The scope this project's goals belong to. Signals for another scope never count. |
| `verifier` | none | Required. argv template run without a shell. In any element, `{signal_json}` (or `{signal}`) becomes the signal JSON, `{scope}` the configured `scope`, and `{goal_id}` the goal's id. The signal JSON is also written to stdin. Exit 0 confirms; non-zero means the refusal no longer stands. |
| `source` | none | Optional argv template run without a shell. `{scope}`, `{goal_id}` and `{since}` (ISO UTC) are filled in. Prints a JSON array of v1 signals on stdout, newest first. Asked only at decision points when no captured signal applies. |
| `verifier_timeout_seconds` | `10` | Up to 60. One `verifier` or `source` run. |
| `decision_budget_seconds` | `30` | Up to 120. All commands in one decision together. |
| `refuse_self_block` | `true` | Refuse the agent's own goal block. |
| `self_block_lookback_turns` | `3` | How many of the goal's latest turns the self-block check reads. |
| `repeat_limit` | `5` | Repeats of one refusal without progress before the normal block applies. |

An invalid setting turns the feature off for that project. When a project has
no `recoverable_refusal` key, Core reads nothing else for it.

To enable it for one project, read the project, merge the key into its
metadata, and patch it with the current revision:

```sh
curl -X PATCH "$CORE/api/v1/engagements/$PROJECT" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"expected_revision": 12, "changes": {"metadata": {
        "...": "existing keys",
        "recoverable_refusal": {"enabled": true, "scope": "my-scope",
                                "source": ["/usr/local/bin/refusal-list",
                                           "--scope", "{scope}", "--since", "{since}"],
                                "verifier": ["/usr/local/bin/refusal-verify",
                                             "--scope", "{scope}", "--goal", "{goal_id}",
                                             "{signal_json}"]}}}}'
```

`changes.metadata` replaces the whole metadata object, so include the project's
existing keys.
