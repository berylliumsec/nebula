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

## Pulled signals (`source`)

Many refusals happen inside commands an agent harness runs in its own shell,
where Core never sees the output. A project can name a `source` command that
lists the refusals its own tooling recorded. Core asks it only at a decision
point, and only when no captured signal applies:

- a stall that would block the goal (`{since}` is the start of the turn);
- the agent's own goal block (`{since}` is the start of the oldest of the
  last `self_block_lookback_turns` turns);
- repeated denials by one project hook that would stop the turn (`{since}` is
  the start of the turn).

The command runs without a shell, with `{scope}`, `{goal_id}` and `{since}`
(ISO 8601 UTC, for example `2026-01-01T00:00:00Z`) filled in, and must print a
JSON array of v1 signals on stdout within `verifier_timeout_seconds`. Core
parses each element strictly, keeps only signals whose `scope` equals the
project's configured `scope` (a project without a `scope` pulls nothing), and
runs the `verifier` on each, right then. One verified signal is enough to take
the no-block path. A failed or timed out command, output that is not a JSON
array, or no verified signal means today's behaviour.

A pulled signal is counted on the goal like a captured one, keyed by gate and
unit within the configured scope, with `origin: "source"`. It is asked for
again, and counted again, at each decision, so a refusal that keeps coming back
reaches `repeat_limit` and the normal block. For a hook-denial stop, the remedy
reaches the agent as a guidance change on the goal.

## Supervisor visibility

Core appends a project event `goal.recoverable_refusal` with the gate, scope,
unit, remedy and `covered_by`, the stage, `captured` (first sighting in a
tool result), `pulled` (first sighting from `source`), `not_acted_on` (the
repeat limit was passed) or `self_block_refused`, and the `origin`: `capture`
when Core recorded the signal itself, `source` when it was pulled. Butler
takes the event up immediately and can open the remedy on the goal's behalf.
Butler's goal hygiene does not auto-resume a goal blocked as
`recoverable refusal not acted on`, and its stuck-turn recovery does not stop
a turn that saw an unresolved refusal within its stuck threshold.

## Settings

Set `recoverable_refusal` in a project's metadata. A conversation's metadata may
override every key except `scope`, `verifier` and `source`.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Turn the feature on. |
| `scope` | none | The scope this project's goals belong to. Signals for another scope never count. Project only. |
| `verifier` | none | argv template run without a shell. In any element, `{signal_json}` (or `{signal}`) becomes the signal JSON, `{scope}` the configured `scope`, and `{goal_id}` the goal's id. The signal JSON is also written to stdin. Exit 0 confirms. Project only. The verifier gets only `PATH`, `HOME` and `LANG` from Core's environment. |
| `source` | none | argv template run without a shell. `{scope}`, `{goal_id}` and `{since}` (ISO UTC) are filled in. Prints a JSON array of v1 signals on stdout. Asked only at decision points when no captured signal applies. Project only. |
| `verifier_timeout_seconds` | `10` | Up to 60. Applies to `verifier` and `source`. |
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
                                "source": ["/usr/local/bin/refusal-list",
                                           "--scope", "{scope}", "--since", "{since}"],
                                "verifier": ["/usr/local/bin/refusal-verify",
                                             "--scope", "{scope}", "--goal", "{goal_id}",
                                             "{signal_json}"]}}}}'
```

`changes.metadata` replaces the whole metadata object, so include the project's
existing keys.
