# Harness failover at usage limits

A Claude harness chat that stops at a usage or rate limit continues on another
Claude account (profile). A Codex chat that stops at a limit also continues on
Claude. Codex is never a failover target: the operator keeps Codex for
independent review. The chat stays where it moved; the operator moves it back.

## Setting

`Engagement.assistant_defaults.harness_failover` (`HarnessFailover`), on by
default:

| Target | Main agent | Subagents |
|---|---|---|
| `codex` | `gpt-6-sol`, effort `medium`, cyber access `daybreakBlue` | `gpt-6-sol`, effort `low` |
| `claude` | `claude-sonnet-5-5`, effort `medium` | `claude-sonnet-5-5`, effort `low` |

Only the `claude` target is used. The `codex` entry remains in the setting for
compatibility but is never chosen. The Claude target may name a
`harness_profile_id`. Without one, Core picks the first eligible Claude profile
by name, other than the limited one. A configured profile that is the limited
one is refused with that reason. The setting is read and written through
`GET`/`PATCH /api/v1/engagements/{id}/assistant-defaults` and Butler's
`nebula.work.set_assistant_defaults`.

## Trigger

`harness_failover.run_turn_on_other_harness` runs when a chat-origin harness
turn ends, in `HarnessRuntimeService._drive_chat_turn`. It runs after model
refusal handling and goal runtime routing, and before capacity recovery. It
acts only when all of these hold:

- `goal_runtime_routing.is_rate_limit_failure` holds for the turn. That covers
  Codex `usageLimitExceeded`/`rateLimitExceeded`, Claude 402/429, Claude's
  "You've hit your limit" and "Your workspace is out of credits" texts and similar. Refusals never count.
- The chat is a saved main chat on a Codex or Claude profile. Subagent chats,
  side chats, temporary chats and archived chats are excluded. Butler's
  scheduled check chats (`butler_recovery_case_id`) keep the check's own account
  fallback in `butler_recovery`.
- Goal runtime routing does not own the goal.
- The project's setting is enabled.
- For a goal turn, the goal is running, or paused for this same error.

## Butler chats

A Butler chat (the Butler panel or a Butler mode thread) on Claude that stops at
a usage, rate or credit limit moves to another Claude account. It keeps its own
model and effort, not the project's failover runtime, and continues once as
Butler. The shared Butler runtimes that mirror that chat (`ButlerFocusRuntime`)
move with it, so Butler's checks and new threads stop starting on the spent
account. A Butler chat on Codex is not moved.

## Target readiness

The target profile must:

- be enabled and not signed out;
- be verified by a successful turn (`turn_state == "verified"`);
- offer the main and subagent models;
- be local-only when the limited profile was;
- unless local-only, permit sensitive data with automatic tool-result sharing,
  because nobody is present to confirm sharing for the unattended continuation.

A profile whose last turn stopped at a limit is not verified, so a spent
account is never chosen, and the limited profile itself is skipped. When no
other Claude profile exists, nothing is recorded.

## Switch and continuation

The switch is `update_chat_assistant_config`, the same writer as the
Assistant settings PATCH. It keeps the MCP selection. The new harness session
receives the conversation through the ordinary harness handoff context. The
handoff stays pending until the vendor accepts a prompt that carries it, so a
first turn that cannot start does not lose it.

Core then starts one continuation turn. It is an instruction to continue from
the saved conversation, never a resend of the failed prompt:

- Goal: Core resumes the goal if needed, then calls `dispatch_running_goal`.
- Ordinary chat: Core calls `dispatch_failover_chat_turn`. If the operator
  already queued a follow-up, that message is the next turn instead.

The continuation's harness turn carries `harness_failover_of` (the limited
turn). If it also stops at a limit, Core records `exhausted` and the chat waits
for the operator. There is no third hop.

## Records

Each outcome is appended to the chat's `metadata.harness_failover` (last 20
entries) and posted as a `chat.harness_failover` project event: `switched`,
`unavailable` (with the reason) or `exhausted`. Outcomes are also logged as
`chat.harness_failover` diagnostics.
