# Fast pace, minimal restrictions

Nebula is built to move fast. Goals, Butler and agents should keep working
without waiting on Nebula's own rate limits, backoffs or pauses for review.
Containment is not Nebula's job: Nebula runs under Mercury, and resource,
host and access restrictions belong there.

## Do not add throttling or blockers

- Do not add rate limits, per-window caps, cooldowns, backoffs, retry
  ceilings or "pause after N attempts" rules to goals, turns, Butler,
  subagents, recovery or deployment. When work fails transiently, continue it.
- Do not add a pause, hold or review gate that stops work only because it
  happened often, fast or repeatedly.
- When you find an existing throttle of this kind, remove it, or default it
  to off. An operator setting may opt back in, but its default is no limit.
- Recording attempts is fine. Use the record for visibility, not to refuse
  or pause.

## What stays

These are not throttling; keep them:

- Integrity and authority rules: no self-approval of goal completion, forged
  sign-off detection, open must-dos, operator-only actions, private-data and
  public-commit guards.
- Explicit operator controls: pause, stop, project holds, and budgets the
  operator set on a goal.
- Timeouts that stop a call from hanging forever, and bounds on stored
  history, buffers or payload sizes that protect memory and storage.
- Limits imposed from outside, such as a provider's 429 or quota. Handle them
  (fail over, wait for the provider's reset), but do not add Nebula's own on
  top.

If a change seems to need a new limit, put the restriction in Mercury or make
it an operator setting that is off by default, and say why in the PR.
