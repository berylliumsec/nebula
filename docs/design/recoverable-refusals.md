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
the arguments the model wrote for a call. A command the model runs can still
print the marker line, so a project that needs proof sets a **verifier**: a
command that confirms the signal was really recorded by the tool. A signal
counts only when the verifier exits 0 within its timeout. A verifier that is
missing, fails, or times out means the signal does not count, and Core behaves
as it would without it.

When the project configures a `scope`, a signal whose `scope` differs never
counts, whatever the verifier says. The verifier receives the configured scope,
never the scope the signal claims. A verifier template that uses `{scope}`
while no scope is configured fails safe: the signal does not count.

Verification is not cached. Core verifies a signal when it captures it (which
decides the hook-denial path), and verifies it again right before each stall
or self-block decision. A pass is never reused for a later decision.

## What Core does with a counted signal

Core stores each counted signal on the turn's tool step
(`recoverable_refusals`) and on the goal (`metadata.recoverable_refusal`: gate,
scope, unit, remedy, `covered_by`, first and last time seen, repeats, turns).

- **Tool result.** Core adds `core_recoverable_refusal` to the result the model
  reads next: `continue: true` and the remedy as an instruction.
- **Repeated hook denials.** A hook denial that carries a counted signal does
  not count toward the repeated-denial stop, so the turn continues and the
  model reads the remedy.
- **Stalls.** When the model stops answering in a goal turn that carries an
  unresolved counted signal, Core does not block the goal. It resets
  `consecutive_stalls`, adds the remedy to the goal as a guidance change from
  `core`, and ends the turn on the remedy text, so the goal continues with its
  next turn.
- **Self-block.** While one of the goal's latest turns
  (`self_block_lookback_turns`) carries an unresolved counted signal, Core
  refuses the agent's own goal block (`goal.block`, or an operator request
  with `block_goal`) and returns the remedy. The goal keeps running. Operator
  and supervisor blocks are not affected.
- **Repeat limit.** The same gate, scope and unit seen more than
  `repeat_limit` times without progress no longer keeps the goal running: Core
  adds no remedy, hook denials count again, and a stall blocks the goal with
  the reason `recoverable refusal not acted on: <gate>`.
- **Progress.** A completed execution tool call that carries no signal
  resolves the goal's earlier refusals. The next signal for the same unit
  starts a new count.

## Supervisor visibility

Core appends a project event `goal.recoverable_refusal` with the gate, scope,
unit, remedy and `covered_by`, and the stage: `captured` (first sighting),
`not_acted_on` (the repeat limit was passed) or `self_block_refused`. Butler
takes the event up immediately and can open the remedy on the goal's behalf.
Butler's goal hygiene does not auto-resume a goal blocked as
`recoverable refusal not acted on`, and its stuck-turn recovery does not stop
a turn that saw an unresolved refusal within its stuck threshold.

## Settings

Set `recoverable_refusal` in a project's metadata. A conversation's metadata may
override every key except `scope` and `verifier`.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Turn the feature on. |
| `scope` | none | The scope this project's goals belong to. Signals for another scope never count. Project only. |
| `verifier` | none | argv template run without a shell. In any element, `{signal_json}` (or `{signal}`) becomes the signal JSON, `{scope}` the configured `scope`, and `{goal_id}` the goal's id. The signal JSON is also written to stdin. Exit 0 confirms. Project only. The verifier gets only `PATH`, `HOME` and `LANG` from Core's environment. |
| `verifier_timeout_seconds` | `10` | Up to 60. |
| `refuse_self_block` | `true` | Refuse the agent's own goal block. |
| `self_block_lookback_turns` | `3` | How many of the goal's latest turns the self-block check reads. |
| `repeat_limit` | `5` | Repeats of one refusal without progress before the normal block applies. |

An invalid setting turns the feature off for that project.

To enable it for one project, read the project, merge the key into its
metadata, and patch it with the current revision:

```sh
curl -X PATCH "$CORE/api/v1/engagements/$PROJECT" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"expected_revision": 12, "changes": {"metadata": {
        "...": "existing keys",
        "recoverable_refusal": {"enabled": true, "scope": "my-scope",
                                "verifier": ["/usr/local/bin/refusal-verify",
                                             "--scope", "{scope}", "--goal", "{goal_id}",
                                             "{signal_json}"]}}}}'
```

`changes.metadata` replaces the whole metadata object, so include the project's
existing keys.
