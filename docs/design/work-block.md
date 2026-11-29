# Work block: thoughts, updates and answers

Entry: project Workbench → chat → any assistant reply. Mockup: Nebula Figma file,
page "Thoughts & answers".

One `WorkBlock` (`ui/src/components/WorkBlock.tsx`) per assistant turn replaces the
transcript's `HarnessThinking`, `ThinkingDisclosure` and compact `ActivityLedger`.
It stays above the answer in every state, so nothing moves when the turn ends.
`ActivityLedger` is still used by the Agents and Butler pages.

| State | Shows |
| --- | --- |
| Working | "Running", the active action or "Thinking", the live timer, a two-line peek at the newest thought or update, counts, failed actions, Host command queue status |
| Needs you | Same, marked "Needs you" while an approval or question waits |
| Writing answer | A harness answer is streaming; counts only |
| Done | "Worked for …" (or "Thought for …" with no actions), counts and files changed |
| Stopped / Failed | The same receipt with the stop reason |

Opened, the block is one timeline, oldest first and followed live: thoughts (time,
thinking tokens, summary / raw / hidden), progress updates, actions with their
existing details and controls, and the harness plan as a strip. Finished turns
with more than six entries get filters; more than 60 entries are windowed.

## Data

- Provider turns: `ChatService._add_usage` records one work step per model
  response in the turn's `request_snapshot.work_steps`; `_completion` copies them,
  with model call IDs mapped to durable tool call IDs, to the message metadata and
  the done frame. Steps hold UTF-16 counts of the thinking and progress text each
  response added (joined by a blank line), not the text, so the browser slices the
  saved reasoning and progress prefix. Long thinking is trimmed from the start, so
  slicing aligns from the end.
- Live provider turns: the browser records the order thinking and prose deltas
  arrived relative to tool starts (`liveWork`).
- `ModelUsage.reasoning_tokens` / `ChatTokenUsage.reasoning_tokens` and
  `ModelResponse.reasoning_visibility` come from each provider adapter.
- Harness turns: ordered activity items. Commentary is an update, reasoning a
  thought, plan items the plan strip. Items keep their first event time
  (`startedAt`) for durations. The Claude adapter streams `thinking_delta` text and
  passes `--thinking-display summarized` when the profile uses the bundled CLI.

## Not covered yet

Routing steps call `complete()`, so a provider tool turn shows each step's thinking
when that step finishes; only the final synthesis on OpenAI-compatible routes
streams. Grok's answer is still buffered until the prompt returns. Gemini's
`output_tokens` excludes thinking tokens.
