# Goal runtime routing

A research goal can run its main agent on different runtimes at different
stages of its Work. For example, the main agent runs on a Claude harness login
while the goal validates, and its subagents stay on a provider model. Bulk
stages (recon, lane promotion, bulk simulation, triage queues, coverage) stay
fully on the provider. The goal drops back when it returns to bulk work.

Routing is off by default. Codex, provider and harness goals that routing does
not own keep working exactly as before, and nothing switches silently.

Code: `src/nebula/v3/goal_runtime_routing.py`. Tests:
`tests/v3/test_goal_runtime_routing.py`.

## Goal models setting (operator UI)

Settings → Automation → Goal models (`src/nebula/v3/butler_goal_models.py`)
is the usual way to configure routing. It saves one row per Work stage label
plus an Any stage default; Butler's next scheduled check-in copies the saved
rows to the applied set, and routing follows that set when the environment
switch below is off. The applied rows become a policy with
`projects: ["*"]`, `default_route` (Any stage), `adopt: true` (every
unpinned goal is owned, so a goal on another runtime is switched at its next
boundary, and a goal whose runtime is changed by hand is pinned through
`released`) and `strict: true` (effort and cyber access are compared too).
Subagent routes from the setting carry `only_if_allowed`, so they choose where
a goal's subagents run without turning subagents on or off. A goal Butler
starts without naming a runtime starts on the Any stage row, and while the
setting is applied Core's built-in Codex goal route is not forced.
`{{nebula.goal_models}}` in BUTLER.md is filled from the applied rows.

A row may list several models, first preferred (`alternatives`). Each becomes
a route; the first carries the stage and names the others in `alternatives`.
A goal on any of them is in policy and stays there, so Butler can move goals
between a stage's models by quota and credits without pinning them; a goal on
none of them moves to the first that is ready. List a model once per account
(for example every Claude profile) to let goals use all of them. A goal moved to a model its stage does not
list (by Butler for capacity, or by hand) is pinned with
`release_kind: "hand"`, and Core unpins it once it is back on a listed model.
A pin placed with the `release` route action stays until it is unpinned
(`auto`). The action records who placed it (`release_kind` and `released_by`:
`operator` for Pin in Goal models or the operator route, `butler` for Butler's
route tool, which Butler uses when the operator asks it to pin a goal).

### Pinned goals keep their runtime

A pinned goal (`runtime_pinned`) keeps its main and subagent runtime and
efforts until it is unpinned. Everything else stays automatic: unpinned goals
still follow their stage's models, and Butler still moves them between those
models by quota and credits.

- Butler's `set_chat_settings` refuses a change to backend, profile, model,
  efforts, service tier, cyber access or the subagent runtime, model or
  effort, with a message that names the pin. Other settings still change.
- Butler's `route_goal_runtime` refuses a named route; `auto` unpins and
  `release` re-pins. Butler pins, unpins or changes a pinned goal only when
  the operator asks: unpin, change, pin again.
- Goal models routing leaves it alone, as for any release.
- Harness failover does not move it to the other harness at a usage limit;
  the goal waits on its own account.
- `goal/handoff` refuses to hand it to a provider goal.

The operator still changes the runtime in the chat's Assistant settings, and
the pin stays on the new runtime. A hand move off the stage's models
(`release_kind: "hand"`) is not a pin. A pin saved before `released_by`
existed is attributed from the newest `released` event's actor.

A switch the setting makes (an adopting policy) confirms any context
compaction the target model needs (`accept_compaction`), as the operator would
in the chat: saving the setting authorizes moving the goal. An environment
policy still stops at the compaction review.

## Configuration (operator)

Both variables are set in Core's service environment. The environment, not a
stored setting, holds the policy: it names Core-wide runtime profiles, only the
host operator sets it, and an agent cannot widen it with the tools it governs.

| Variable | Meaning |
|---|---|
| `NEBULA_GOAL_RUNTIME_ROUTING_ENABLED` | Master switch, default off. Off, routing reads and changes nothing, and the operator route and Butler tool refuse. |
| `NEBULA_GOAL_RUNTIME_ROUTING` | The policy as JSON (shape below). An invalid policy routes nothing and records a diagnostic. |

Policy shape:

```json
{
  "routes": [
    {
      "name": "validation",
      "stages": ["Validation", "Runtime", "Reporting"],
      "main": {"backend": "harness", "harness_profile_id": "<Claude harness id>",
               "model": "claude-opus-5-5"},
      "subagents": {"provider_id": "<provider id>", "model": "<provider model>",
                    "reasoning_effort": "high"},
      "fallback": "bulk",
      "fallback_cooldown_seconds": 900
    },
    {
      "name": "bulk",
      "stages": ["Recon", "Lane promotion", "Simulation", "Triage", "Coverage"],
      "main": {"backend": "provider", "provider_id": "<provider id>",
               "model": "<provider model>", "reasoning_effort": "high"},
      "subagents": {"provider_id": "<provider id>", "model": "<provider model>",
                    "reasoning_effort": "high"}
    }
  ],
  "promotion": {"review_rejections": 2, "route": "validation"},
  "projects": ["<project id or name>"],
  "goals": []
}
```

- `stages` are matched case-insensitively against the goal chat's Work stage
  key or label. The stage is the one the Butler board shows: the stage of the
  newest open Work item assigned to the goal chat, labelled by its project or
  nearest ancestor (`chat_work_stage`). A stage belongs to at most one route.
  A stage no route lists leaves the runtime as it is.
- `main` names `provider_id` for `backend: provider` or `harness_profile_id`
  for `backend: harness`. Its `reasoning_effort` is the provider effort, or the
  harness effort the model advertises.
- `subagents` names one of `provider_id` or `harness_profile_id`, a `model`
  and an optional `reasoning_effort`. Without it, a harness route turns
  subagents off and a provider route keeps the goal's subagent choice. It is
  the bulk tier.
- `deep_subagents` (same shape) is the deep tier: `start_subagent` with
  `tier: deep` runs there. Core reads it from the goal's current route when
  the subagent starts (`deep_subagent_runtime`); it is never compared or
  switched, so changing it moves no goal. A pin records the deep tier the goal
  had (`pinned_deep_subagents` in the routing state) and keeps it; a goal
  pinned before tiers existed follows its route's deep tier. Without one,
  deep work runs on bulk and the start result says so.
- A model a Goal models row lists may carry its own `subagents`. Its route then
  uses them for the bulk and the deep tier, on the profile they name; the
  row's other models keep the row's tiers. `max` effort is for harness
  subagents only. A Core from before this field cannot read a row that sets
  it (an unset one is not written), so clear it before rolling code back.
- A Goal models row's subagent effort is kept for harness subagents too, when
  the row names its subagents. Subagents that only follow the main agent, or a
  fallback, are not forced to its effort. In a row with several models, bulk
  subagents on the goal's own harness model run on the goal's account.
- `fallback` names the route a rate-limited harness turn runs on.
  `fallback_cooldown_seconds` (default 900) is how long the goal stays there
  before the harness is tried again.
- `promotion` moves a goal to `route` once its independent reviews have sent it
  back (`REJECT` or `NOT_READY` in the goal's `independent_reviews` history)
  `review_rejections` times. The default is 2.
- `projects` is required. Use `"*"` for every project. `goals`, when set,
  narrows routing to those goal chat or goal ids. Use it for a staged rollout.

## A stage that opens as a goal of its own

A Goal models stage row may carry `handoff` (unset by default):

```json
{"stage": "Build", "main": {"...": "..."}, "subagents": {"...": "..."},
 "handoff": {"entry_check": "<what a reviewer must confirm>",
             "completion_criteria": ["<default criteria of the new goal>"]}}
```

Work ready for that stage then leaves the goal that found it, so that goal
stays on its own models. Butler calls `nebula.supervisor.hand_off_stage` with
the goal, its Work item, the objective and the evidence. Core:

1. has a fresh reviewer, from the new stage's Independent reviewer row, decide
   whether the evidence shows `entry_check`. This review never touches the
   first goal's completion proposal or its closure review;
2. on `ACCEPT` or `ACCEPT_WITH_RESIDUALS`, opens one goal on the row's first
   usable model, with the row's effort and subagents, moves the item to it at
   the new stage, starts it, and notes the first goal;
3. on `NOT_READY` or `REJECT`, changes nothing except a note to the first goal
   with the reviewer's must-dos.

`unproven_reason` opens the goal without the review, for work the first goal's
model refuses. Showing the condition is then the new goal's first completion
criterion. A repeated call for the item finishes any step an interrupted call
left, without a second review, and joins the open goal. An item whose title,
description or stage changed during the review is not handed off. An item given
back to the first goal needs a new review, once its earlier goal has ended. Each decision is kept on the first
goal in `metadata.stage_handoffs` and in the supervisor audit log. The new
goal requires an independent closure review. Both conditions are the
operator's words; Core gives them no meaning of its own. The tool needs
supervisor powers, and rows take effect like any other: saved, then applied at
Butler's next check-in, with no restart. Existing Work items are not moved.

## Ownership: never silent

Routing changes only a goal it owns. A goal becomes owned in one of two ways:

1. **In policy.** The goal's current Assistant settings already match its
   route, or so does a switch already waiting for idle. This covers a goal
   switched by hand through `PATCH /chat-sessions/{id}/assistant-config`.
   Routing records `in_policy` and changes nothing: no new switch, no
   overwrite, no duplicate pending switch. Matching compares the main backend,
   profile and model, and the subagent runtime and model when the route names
   subagents. Reasoning efforts are not compared.
2. **Explicit route.** An operator or Butler route action names the goal.

A goal whose runtime differs from its route and that routing does not own is
recorded as `out_of_policy` and left alone. The record is made once per route
and runtime. If an owned goal's runtime is changed by hand, routing releases it
(`out_of_policy`, `owned: false`) and does not change it back until an
explicit route action.

State lives on the goal chat in `metadata.goal_runtime_routing`: `owned`,
`applied` (the runtime routing chose), `route`, `status`, `override`,
`cooldown`, `deferred`, `main_models` and the last 50 `events`. Each event is
also added to the project's events as `goal.runtime_routing`, with the old and
new runtime, the reason and the actor.

## Applying a route

- **Code path.** A switch is `update_chat_assistant_config`, the writer behind
  `PATCH /chat-sessions/{id}/assistant-config`. It validates the selection the
  same way, and `RuntimeSwitchService` binds a new harness session or provider.
  The goal's `mcp_server_ids` are carried into every routed selection.
  Moving from a harness back to a provider keeps the MCP, hook and subagent
  choices, where a manual switch resets them.
- **Turn boundary.** Automatic routing runs in `RuntimeSwitchService.settle`.
  Every goal dispatch and continuation calls it before it starts the goal's
  next turn: provider continuation, provider dispatch, harness dispatch, the
  idle-goal reconcilers and resume. The stage read there is the one the next
  turn runs under. Core does not hook Work stage writes: a switch can only
  take effect at a boundary anyway, there are several writers, and the
  boundary read is never stale.
- **Never during a turn.** If the chat is busy (a turn, approval, claim,
  running subagent or a follow-up the operator queued), automatic routing records
  `deferred` and the next boundary applies it. An explicit route on a busy goal
  saves the existing waiting-for-idle pending switch, which Core applies when
  the goal goes idle or at its next boundary. Running subagents hold back an
  explicit route only when it changes the harness profile or provider.
- **Verified harness only.** Core refuses a route to a harness profile that is
  disabled, does not advertise the model, or has no verified Check/Test turn
  (`capabilities.turn_state` is `verified` and sign-in has not failed). A
  harness route this goal left on a rate limit may be retried even though that
  failure marked the profile's last turn failed.
- **Mixed runtimes.** A harness main agent with provider subagents uses the
  existing harness subagent gateway (`subagent.start` and the related tools).
  Children run on the routed provider and model and inherit the goal's MCP
  selection.
- **MCP on the harness.** The goal's selected MCP servers and Core's gateway
  tools (`work.*`, `goal.*`, `subagent.*`) reach a Claude turn through the one
  Nebula gateway MCP server that the adapter passes to the CLI.

## Explicit route

Operator:

```
POST /api/v1/chat/sessions/{session_id}/goal/runtime-route
{"route": "validation", "reason": "validate the candidate", "dry_run": false}

GET  /api/v1/chat/sessions/{session_id}/goal/runtime-route
```

Butler (supervisor kill switch on, project or hygiene projects only, audited):

```
nebula.supervisor.route_goal_runtime
{"session_id": "...", "route": "validation", "reason": "...", "dry_run": true}
```

`route` is one of these:

- A route name. It pins the goal to that route until another action changes it.
- `auto`. Routing owns the goal and follows its stage and promotion rule.
- `release`. The goal keeps its current runtime, and routing stops changing it.

`dry_run` returns the plan without changing anything: the route, the reason,
the from and to runtimes, whether the goal would switch, and any busy reason.

## Rate-limit fallback

A harness goal turn can stop at a usage or rate limit. Core classifies that as
any of these:

- diagnostic `rate_limited` or `quota_exhausted`
- Claude's `api_error_status` 429
- a vendor `rateLimitExceeded` or `usageLimitExceeded`
- error text such as "usage limit", "rate limit" or "hit your limit"

An owned goal first continues on the same model on another account its stage
lists, when one is ready. It stays there: no cooldown is recorded, because that
account is also in policy. `limited_profiles` in the routing state names the
accounts this goal was limited on within `fallback_cooldown_seconds`, so spent
accounts never bounce a goal between them.

The same move happens before a turn when the goal's account is already spent
(`account_spent`: its last turn failed on a limit, and its reported window has
not reset). A spent account is offered again once its window resets, because
only a turn marks it verified. Other failures, such as a timeout, move nothing.
Pins and named routes are never replaced.

When no other account is ready and the route names a `fallback`, Core does
these things in order:

1. Records `cooldown` (`route`, `until`).
2. Switches the goal to the fallback route and records a `rate_limit_fallback`
   event.
3. Resumes the goal if that turn paused it.
4. Runs the next turn on the fallback runtime instead of leaving the goal
   paused.

While the cooldown lasts, each boundary keeps the fallback. After it ends, the
next boundary moves the goal back to the harness. A transient 429 that the
existing one-time retry covers is first retried on the harness. The fallback
is not used when the step, time or token budget is spent, or the operator has
paused the goal.

## Reviewer independence

The independent reviewer may be any model, including the goal's current,
pending or routed main model and its own harness profile. Independence comes
from the review itself: a fresh call that gets only the completion criteria,
proposal, must-dos and evidence bytes, never the goal's conversation. In
unrestricted mode a harness reviewer also gets Butler's host access to verify
those claims itself.

## Rollout plan

1. Run Check and Test turn on the Claude harness profile. Confirm the provider
   model is enabled, allowlisted and tool-verified.
2. Set the policy with `"goals": [<two goal chat ids>]` and enable the switch.
   Read each goal's `GET .../goal/runtime-route` and check `in_policy` or
   `out_of_policy`. Use `dry_run`, then route each goal with `auto`.
3. Compare the two goals against unrouted peers for a few stage cycles. Check
   switch events, deferred switches, fallbacks and cooldowns, review verdicts,
   cost and stage throughput.
4. Widen `goals`, then clear it and list whole `projects`. Goals already
   switched by hand are recorded as in policy and are not switched again.
5. To roll back, clear `NEBULA_GOAL_RUNTIME_ROUTING_ENABLED`. Goals keep their
   current runtime, and nothing switches back.
