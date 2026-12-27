# Conversation history and working context

This describes provider-backed chat on `main`. It distinguishes the durable
record from the input assembled for a particular model call. The
[state diagrams](design/assistant-context-state-machine.md)
map these rules to request and recovery states. The separate [design proposal](design/openrouter-native-harness.md)
contains future work; its unchecked items are not claims about current behavior.

## Boundaries

| Boundary | Owner | What persists | What the next model call receives |
| --- | --- | --- | --- |
| Conversation | Core `ChatSession` and `ChatMessage` | Original, sequenced user/assistant messages, selected context attached to each turn, metadata, and retraction history | The active transcript reconstructed from stored messages, subject to conversation compaction |
| Provider turn | Core `ChatTurn` and append-only step ledger | Tool intent, result, status, latest step projection, and checkpoint rows | Conversation input plus this turn's replayable calls/results or compact receipts |
| Context snapshot | Core `ContextSnapshot` | Immutable derived memory, source IDs/sequences/hash, model, prompt version, usage, and success/failure | Memory and selected original excerpts when old conversation messages are archived from the request |
| Tool output and artifacts | Core tool-call ledger and artifact store | Full retained output and artifact references | In a turn: recent results in full, older ones as receipts or checkpoint entries. In later turns: a bounded tool-activity block on each answer, with ids that read the output again |
| Working notes | Core `ChatWorkingNotes`, one per conversation | The assistant's own markdown notes (`notes.write`, at most 8 KiB), revision, time, and writing turn | The notes as a turn starts, after the operator's message; the latest notes inside each checkpoint written during the turn |

A **turn** is one user request and the assistant's response, potentially including
many provider calls and tool steps. A **provider call** is one request to the
selected model. A **checkpoint** compresses *tool history inside a turn*; a
**snapshot** summarizes *older conversation messages across turns*. Neither
rewrites the canonical transcript or turns a derived summary into evidence.

### What is sent, by example

1. The operator sends user message A. `prepare_async` selects a runtime,
   assembles instructions and A, checks capacity, and starts a durable turn.
   Nebula operator-help articles and, when the request includes project
   knowledge, project document chunks retrieved for A travel as a labeled
   reference block appended to A in the request, after A's own text and
   selected context: operator help as Nebula's own product documentation,
   project knowledge as untrusted JSON data, neither as instructions. Every
   provider call of the turn, and a resume of it, sends the same block; the
   stored A never contains it. When they apply, the same block also carries
   linked-memory entry cards (a project at the `inject` stage, see
   [Linked memory](LINKED_MEMORY.md)), Butler's memories recalled for A in a
   Butler chat, and the active goal's progress.
2. The model calls a tool. Core records the step and result. On the next
   **provider call in the same turn**, `_with_tool_history` sends the same
   conversation input plus that turn's replayable tool call/result history.
3. The assistant finishes and Core saves assistant message B. The operator
   sends message C. `_merge_history` reconstructs A, B, C from canonical
   messages (and the selected context saved with A/C). A is replayed without
   its reference block; C carries its own. It does **not** append
   the previous turn's raw tool transcript to the new request. B is sent with
   a **tool activity** data block rendered from its stored
   `metadata.tool_results`: for each step, the tool, status, what it acted on
   (`did`, the main argument, redacted, at most 120 characters), Core's result
   summary (at most 160 characters, left out when it only lists the result's
   keys), its `tool_call_id`, and up to four artifact ids. The block is at
   most 2,500 bytes. It keeps every failed, denied or unsettled step first,
   then successful steps whose output only their artifact ids reach again
   (a command's output), then other successful ones, the most recent of each
   first; it lists them in the order they ran and counts the rest. It is
   derived from stored metadata only, so it is the same bytes on every later
   request. The full output stays in
   the ledger and artifacts, and `tool_output.search` (by `tool_call_id`) or
   `tool_output.read` (by artifact id) reads it from any later turn of the
   same conversation, never from another conversation. The operator's
   transcript shows B's text alone.
   In a goal conversation, requests send only the latest three answers this
   way. Each older answer keeps the first 600 and last 1,200 characters of its
   narration (all of it when the narration is 2,500 characters or less). Its
   tool activity is left out, and a bracketed note says what was omitted
   (`_with_earlier_goal_answers_trimmed`). The trimmed form depends on the
   answer alone, so it is the same bytes on every later request: each new turn
   changes one older answer, and the prefix ahead of it stays cached. Request
   sizing, including background pre-compaction, counts the trimmed form; the
   compactor and retrieved excerpts read the whole stored answer.
4. If the A/B/C history becomes too large, `_model_context` replaces its older
   portion in the request with a sourced snapshot's memory, carried as a
   labeled block at the start of the first message kept verbatim, and can add
   matching original excerpts after the current message. Neither goes into
   the instructions. The stored A/B/C messages remain intact.

Project instructions, current goal/plan/skills, unresolved questions, and
permissions are assembled from their current authorities for each applicable
turn. For example, the project-root `AGENTS.md` is read again rather than
trusted to a summary. A pending approval or recovery turn prevents a new user
turn before retrieval or compaction. A memory summary never grants permission,
resolves an operator question, or proves that a tool effect completed.

### Attached images

An image is sent within 2,576 pixels on its long side. When that would leave the
short side of a long screenshot under 700 pixels, its text could not be read, so
the stored original is cut into two to four parts of its full width (or height),
up to 2,400 pixels long with 80 pixels of overlap. Each part follows a text such
as `Part 2 of 4, top to bottom`. The same image always gives the same parts, so
the cached beginning of a request stays the same. The last cut images are kept
in memory (32 MB); the others are cut again when a turn needs them.

A long image is sent as one scaled image, and the model is told so, when:

- it needs more than four parts (over 9,360 pixels). The composer then says
  "This image is too tall to read in full. Crop it or attach it in parts.";
- the parts of one message would take more than a quarter of the model's window;
- the request would pass 90 images or 16 MB of image data. The newest message
  with parts keeps them if that is enough;
- the model is not a Claude, GPT or Gemini model. Other routes can refuse more
  than a few images.

A part counts one token for each 28-pixel square, at most 4,784; any other image
counts 2,048. A 900 x 9,000 page is about 11,000 tokens in parts. Codex chats get
the same parts. Claude Code and Grok chats take no attached images. Claude models
before 4.7 scale each part to 1,568 pixels on its long side themselves, so small
text in a long screenshot may still be hard to read there.

## Conversation compaction

`resolve_context_limits` sizes the selected provider/model request. Known
catalog and verified route limits, explicit profile caps, and a labeled safe
fallback feed one resolver. For verified OpenRouter routes, the smallest limits
across routes eligible for the required parameters apply. The fallback window is
8,192 tokens with a 2,048-token output allowance when reliable capacity is
unknown. This is an estimate, not a promise from the provider.

The default trigger is `floor(0.60 × input_capacity)`. Input capacity is
the selected model's resolved context window minus reserved output, also capped
by any separate input limit. **Working input capacity** equals that resolved
input capacity; there is no fixed 200,000-token ceiling. For example, a model
with a 1,000,000-token window and 32,000 reserved output tokens has 968,000
input tokens available and a 580,800-token compaction target. A configured
**Context window** remains a cap on the model's window, not an opt-in to a
different working-context policy. Hard capacity checks retain the full resolved
input capacity. `compacted_input_target`, `floor(0.60 × input_capacity)`,
is not a size the assembled request is reduced to: it only sizes the
compactor's output allowance (see [The compactor](#the-compactor)). The
effective values depend on model, route, output request, and profile.

The context status reports which limit sizes the working context as
`binding_limit`: `model`, `configured`, `route`, or `fallback`. `window_limit`
names the limit that set the window itself. The Working context meter uses the
same model-relative target as request preparation. The older `ceiling` binding
value remains readable for compatibility with historical status data.

Provider tool definitions and standing instructions have durable owners outside
the compacted transcript. Loaded tool schemas are rebuilt from Core's exact
session-manifest revision; a catalog directory or ranking suggestion is not a
loaded definition. Native harnesses retain their existing tool-loading behavior.
Current standing instructions survive independently of a lossy summary, through
the adapter's verified durable instruction channel or a fresh context when an
instruction version changes. Stateless providers still require the current
instructions and native declarations on every request.

The estimate compared with the trigger counts everything the request will
carry: instructions and messages (the current message's reference block
included), the conversation's working notes, and for
a tool turn the function declarations (converted exactly as routing sends
them), the routing instructions, and a reserve for the largest on-demand
catalog picks the ranker could still add. Core estimates about three UTF-8
bytes per token. A turn's replayed tool history is estimated in the shape
adapters send it: each routing response once, with its prose and its
reasoning's text once however many fields repeat it (OpenRouter sends a thought
as both `reasoning` and `reasoning_details`; the route counts it once), each
call with its result, and none of Core's bookkeeping (the route and model a
reasoning state came from, the group and status repeated per call). On
DeepSeek V4 via OpenRouter, Core had counted a request's replayed reasoning at
941 tokens where the route billed 206; with the wire-form estimate the
retention eval's long tool turn (s2) reports 0.91 of its estimate, up from
0.81. After each
turn whose last provider request reported at least 1,000 input tokens, the
conversation records `reported / estimated` for that provider profile and
model in `ChatSession.metadata.context_calibration`, smoothed (half the new
sample, half the previous factor) and bounded to 0.6–1.5, in the same session
write that saves the answer. Conversation compaction's trigger scales its
whole estimate (the tool reserve included) by that factor. In-turn clearing and
hard capacity checks count an assembled request with
`calibrated_request_estimate`: its text (instructions, messages) scaled by the
factor, never below 0.8 of its raw estimate for a capacity check, and its
function declarations and replayed tool history never below their raw estimate
(only up, with a factor above 1). That JSON is counted at three bytes a token
or more (DeepSeek counted 0.94 and 1.02 of its estimate but 0.62 of prose;
Claude on OpenRouter up to 1.16 of a tool turn), so a calibration learnt from
text would let a tool-heavy request run past its target or overfill the
window. Counting both the same way, a request that clears nothing is not then
refused by the capacity check. After a provider context-length rejection the
rest of the turn uses the raw estimate. The calibration assumes `input_tokens`
is the provider's whole prompt, cached tokens included.

The context endpoint's `estimated_input_tokens` (the Workbench meter) uses the
same accounting: the latest turn's `reserved_input_tokens` for tools,
routing instructions and the working notes, scaled by `estimate_calibration`. It still excludes goal,
skill, and operator-decision instructions, retrieved help or knowledge, and
excerpts, which are known only when a turn is assembled. The last provider
request has a separate recorded estimate, with the provider's
`reported_input_tokens` and `reported_cached_input_tokens`.

When the estimate exceeds the 60% target, `_model_context` does the steps
below. Before summarizing anew, it waits for a background compaction of the
conversation that is already running (see
[Background pre-compaction](#background-pre-compaction)).

1. Refuses to proceed only if the current user message, required instructions
   and tool reserve exceed hard input capacity. A conversation with nothing
   durable to archive (a new chat) is sent unchanged while it fits capacity.
2. Reuses the latest ready snapshot, without a model call, when it covers
   exactly the stored messages up to its boundary (the same message IDs and
   the same canonical content hash) and every later message fits beside its
   memory.
3. Otherwise keeps a recent, complete tail beginning with a user message,
   initially budgeted at 40% of what the target leaves after instructions and
   reserve, while always retaining the current message, and summarizes the
   older canonical messages, including the selected context originally
   supplied with them, through `ContextCompactor`. The compactor's objective is
   the active goal's objective, or none: the latest message ("thanks") is no
   guide to what later turns served by the same memory will ask. The selected
   model produces structured memory: lists whose every item cites the
   canonical messages that support it, and a short free-text summary (see
   [The compactor](#the-compactor)).
4. Sends the memory as a leading block of the first kept message, labeled as
   derived history rather than instructions, and appends up to eight matching
   original transcript excerpts (as JSON data, within a fifth of the target and
   the room left) after the current message's own text, selected context and
   reference block. Excerpts are matched to the operator's words, not to the
   reference block. The conversation's working notes follow them, and within
   a turn the tool-history checkpoint follows those.
5. Never leaves a message out. Every canonical message in the active
   projection is either sent verbatim or covered by the snapshot that is sent.
   Over the target, the excerpts go first; then the compaction boundary moves
   forward past the messages that do not fit, and the archive is compacted
   again, at most three compactions per request. A request still above the
   target is sent when it fits input capacity (diagnostic
   `chat.context.over_target`); only a request above capacity fails. When the
   instructions, tools and current message alone exceed the target, input
   capacity is the goal, so turns do not compact again chasing a target no
   compaction can reach. If compacting past a later boundary fails, the
   boundary already compacted serves when it fits capacity.

The memory block is rendered from the snapshot alone, and what can change
every turn (the reference block, the excerpts, then the working notes) comes
last. Nothing retrieved for one message enters the instructions. So between
compactions each request repeats the previous request's instructions and
messages byte for byte up to the previous current message, and provider prefix
caches keep hitting. The stored message never contains any of these blocks;
the next turn replays it without them. One exception stays in the instructions: when a tool
step failed, final synthesis adds operator help matching the observed failure
to that request's instructions, which already differ from routing's.

### Provider prompt caching

Prefix stability is what lets a provider serve the repeated part of a request
from its cache. OpenAI, DeepSeek, Gemini 2.5+, Grok and most other routes reuse
a repeated prefix on their own. Claude reuses one only up to an explicit
breakpoint, so the Anthropic, Bedrock and OpenRouter adapters mark them
(`providers.py`), at most four per request:

* the last tool definition and the instructions (through OpenRouter, the
  instructions only, which Claude renders after the tools);
* the newest message, so the next step or turn reads everything up to it;
* the operator message before the current one, which stays put while the
  current message gains a checkpoint and older results are cleared;
* the current operator message, ahead of the tool replay, when a breakpoint
  is still free.

Breakpoints go only where a route is known to accept them: every Claude model
on the Anthropic Messages API, Claude 4 and later on Bedrock (`cachePoint`
blocks), and `anthropic/*` models through OpenRouter. Other OpenAI-compatible
endpoints are never sent `cache_control`. A one-shot request (compaction,
naming: one message, no tools) marks only its instructions, so it does not pay
Claude's cache-write premium on content nothing reads again. OpenAI itself is
sent the chat session id as `prompt_cache_key`. A profile can turn all of this
off with `options.prompt_caching: false`.

Usage is normalised across adapters: `input_tokens` is the whole prompt,
cached tokens included (Anthropic and Bedrock report cache reads and writes
beside a smaller `input_tokens`, which Core sums), `cached_input_tokens` is the
part read from the cache, and `cache_creation_input_tokens` the part written to
it. Goal budgets, calibration and cost estimates all read `input_tokens` that
way.

Cost (compaction snapshots, mission specialists and their cost budgets) is what
the route billed when it says so: OpenRouter's `usage.cost` prices the upstream
endpoint that served the request (with the operator's own upstream key, the
upstream's charge is added to OpenRouter's fee), and a sum of responses keeps
it only while every part was billed. Otherwise one formula estimates it:
uncached input, cache reads, cache writes and output, each at its own rate.
Rates come from the profile's `input_cost_per_million`,
`output_cost_per_million`, `cached_input_cost_per_million` and
`cache_write_cost_per_million` options, else from the model's OpenRouter
catalog prices. The listed price is the cheapest endpoint's and routing may pick
a dearer one, so once capability verification has measured the model's
endpoints each price is the highest any of them charges at any hour. An
unpublished cache-read price is the input rate and an unpublished cache-write
price 1.25 times it. A route with no prices costs nothing.

## Reference material relevance

Two kinds of reference material are retrieved per turn and ride on the current
message (see [What is sent](#what-is-sent-by-example)). Each is attached only
when it is about the operator's request.

**Nebula operator help** (`operator_help.py`). Articles are scored against the
message and its selected context, as before. An article is attached only when
at least 15% of the *operator's own words* (not the selected context) are about
its topic (`_MIN_TOPIC_SHARE`), then only while it holds up against the best
match (a third of its score when the message names the article's keyword
phrase, three quarters otherwise), and at most three articles. A selection can
reorder the articles a question is about but cannot add one to an ordinary
message. Final synthesis after a failed tool step passes
`observed_failure=True`: its queries are Core's failure receipts, which name no
topic, so the topic-share rule is skipped there.

**Project knowledge** (`knowledge_rerank.py`). The retrieval planner's searches
find candidate chunks with the local embedding index as before. A local
cross-encoder (`mixedbread-ai/mxbai-rerank-xsmall-v1`, quantised ONNX, pinned
by commit, size and SHA-256, downloaded in the background into a 0700 model
directory and never waited for by a turn) then scores the best eight candidates
against the operator's question and every planned search. Up to 16
sentence-sized windows of the candidates (`passage_windows`, those sharing word
stems with the question or a search first, `MAX_WINDOW_PAIRS`) are scored too,
and a chunk keeps its best window's score, so one answering sentence in an
1,800-character chunk is not diluted by the rest. The best chunk is attached
unless the reranker confidently rejects it (`BEST_THRESHOLD`, −2.4), with any
chunk within 0.8 of it (`NEAR_BEST_MARGIN`); further chunks need −0.8
(`RELEVANCE_THRESHOLD`). A message with no
subject of its own ("thanks", "ok, continue") skips knowledge retrieval. While
the model is unavailable, or with `NEBULA_V3_KNOWLEDGE_RERANKER=off`, retrieval
attaches the nearest chunks as it always did. The model belongs to the host's
shared knowledge index (`create_host_knowledge_index` in
`runtime_host_services.py`), stored under `<data-dir>/knowledge-models`
(`NEBULA_V3_KNOWLEDGE_MODELS_DIR`); a model already on disk starts loading on a
background thread when the host opens the index. In supervisor mode, execution
workers read its readiness and send scoring requests through the shared index
(`remote_knowledge.py`), so project knowledge never leaves the host for
reranking. On a labelled set of 50 questions the reranker keeps
14/14 lexical and 15/15 paraphrased questions' documents and attaches nothing
to 13/13 unrelated ones (before: all 13 attached documents); choosing its lines
on 49 questions and testing the 50th, in turn, keeps 14/15 paraphrases.

**`knowledge.search`** (`knowledge_search.py`). Every provider tool turn whose
project has ready knowledge that may reach the selected model (a local model,
or a cloud model allowed sensitive data with the knowledge confirmation) is
offered `knowledge.search`, whatever the message, so the tool list stays stable
across turns. It is how the model recovers a document that automatic
attachment left out. It reuses the harness gateway's search: local-only
sources never reach a cloud model, and a cloud model gets redacted text. Its
results are not gated but ranked, each labelled `strong`, `possible` or `weak`,
and the chunks it delivered join the answer's citations (weak ones only when
the answer names their chunk id). A harness's gateway `knowledge.search` is
cited the same way. Search results, like every tool result, must
fit the 8 KiB a result may carry to the model (`tool_results.fit_model_result`
keeps as many whole results as fit and says how many were left out).

A tool turn whose request is served by a snapshot is also offered
`conversation.search`, which returns matching passages of the archived
originals: chunked, ranked with BM25 plus an exact-identifier boost, and fused
with the local embedding model's ranking when that model is already loaded
(`context_retrieval.py`). The same ranking chooses the excerpts above.
`knowledge.search` is a separate tool and does not depend on compaction.

Each of the two searches has a per-turn allowance (`search_allowance.py`).
Once a turn has run eight searches of one kind (`TURN_SEARCH_BUDGET`), or its
last three found nothing, Core answers that kind of search itself, in any
later routing response, without running it:

* The searches one response asks for run together or not at all.
* The answer is an ordinary result, not an error: the search did not run, so
  answer the operator's request as asked from what is already known.
* It also points to `tool_output.search` for an earlier result cleared from
  the model's context.
* The count comes from the turn's ledger, so a turn resumed after a restart
  keeps it.
* Answered searches spend no tool budget. Each counts as a routing deviation,
  so after three responses of nothing but such searches the turn stops routing
  and answers.

### Background pre-compaction

Compacting takes provider calls, and the first compaction of a conversation can
take a minute or more (60–134 s measured with `deepseek/deepseek-v4.1-flash`).
The turn that crosses the target used to wait for all of it. Instead, once a
provider turn's answer is saved, Core checks the conversation with the context
meter's accounting (saved messages, the turn's base instructions and the latest
tool reserve, calibrated). Past 60% of the target, it compacts in the
background the boundary the turn that crosses the target would choose. The next
operator message is assumed as long as the last one, and the messages sent
until the crossing count toward the tail that turn keeps, so the snapshot
archives what a compaction at that point would. It is skipped while the latest
ready snapshot would still serve the next turn.

* It uses the turn's provider and model, the same per-conversation compaction
  lock as a turn, and the active goal's objective. A running goal pays for it,
  and it is skipped when the goal's remaining budget cannot cover the archive
  plus a minimal answer. Provider privacy is checked again, and a disabled
  provider or a runtime the operator switched away from is skipped.
* At most two run at once across Core; turns the operator starts never wait
  for that slot.
* The conversation keeps being sent whole while it fits the target. The
  snapshot waits, and the turn that crosses the target reuses it through step 2
  of the list above, without a model call.
* A turn the current snapshot still serves never waits. A turn that needs a
  new snapshot while one is being compacted waits for it and reuses it. If
  the background compaction has not started yet, the turn cancels it and
  compacts for itself.
* The snapshot is not free. The first background boundary is set when the
  conversation passes 60% of the target, so it can serve a turn or two fewer
  than a compaction at the crossing turn would have. When turns follow each
  other within seconds, a turn can arrive while the next background
  compaction is still running and wait for the rest of it.
* Nothing here can fail or delay the turn that triggered it. A failure records
  `chat.context.precompaction_failed`, and the next turn compacts for itself.
  Core shutdown cancels a running background compaction before anything is
  stored, so after a restart the next turn compacts as it always could.
* Diagnostics record `chat.context.precompaction_started`, `_succeeded`,
  `_skipped` (with a reason; the ordinary "below the threshold" and "snapshot
  still serves" outcomes are not recorded) and `_failed`.
* Harness-managed chats and exchanges without a durable conversation are never
  pre-compacted.

The context endpoint describes the next request. While the conversation fits
the target it reports `not_needed` with no snapshot, even when one has been
prepared in the background or survives an edit that shrank the conversation.

Snapshots are immutable, scoped to one chat session, and keyed for reuse by
canonical source content, provider/model, and prompt version. A ready snapshot
keeps serving while the later messages still fit and its covered messages match
it by ID and content. An edit (even in place) or retraction of a covered message
forces fresh compaction. A summarization problem degrades the memory rather than
failing the turn (see [The compactor](#the-compactor)); only capacity and budget
errors record a failed snapshot and return an error, and Core never silently
drops the old messages. The context API exposes status, the served snapshot's
`quality`, limits, source references, coverage, usage, and cost, but no
mutation route: `GET /api/v1/chat/sessions/{session_id}/context`.

### The compactor

`ContextCompactor` is shared by chat and provider-backed missions. Its prompt
(`CONTEXT_PROMPT_VERSION = "nebula-context-v2"`) is fixed instructions plus a
bare JSON schema; both are byte-identical on every call so a provider's prompt
cache can serve them. It asks, in this order, for the operator's requests (in
order, close to verbatim), the current state and next step, corrections,
constraints, decisions with reasons, confirmed facts, attempts and their
outcomes (failures included), exact references (paths, URLs, hosts, commands,
IDs), open questions, and last a summary of at most about 200 words, so an
answer the output limit cuts off loses the least. Pleasantries, superseded
plans, and bulky output already referenced by an ID are dropped. Source text is
presented as data, never as instructions. The request states its answer limit
(`answer_limit_tokens`). The full guidance may take at most half of the input
capacity; a smaller model (roughly under 3,000 input tokens) gets a brief form.

Each source is sent as a short id and its text (`m12` for chat message 12), and
the model cites those ids; Core maps them back to canonical references. A
whole reference with its UUID cost about 35 output tokens per citation, which
cut memories off on small allowances. The objective (the active goal's, or none)
only tells the model what the work is for; the model never writes or answers
it, and Core copies it into the memory. When no objective is supplied, none is
sent and none is reserved.

**Sizing.** A compactor call may write
`min(max_output_tokens, max(1,024, floor(0.05 × compacted_input_target)))`
tokens, lowered further only so that two memories still fit one roll-up request
on a small window. On the 8,192-token fallback window that is 1,024 tokens
(previously 184). Every request stays within the model's input capacity; the
instructions, schema, and objective are reserved first from the working input
capacity, and 60% of the remainder is the budget for one group of sources.
Segments scale with the model's resolved input capacity. Long source sets are split into groups
greedily from the start. Each group becomes a memory; memories that fit the
allowance together are unioned mechanically (no call, nothing lost), and only
memories that must be compressed are rolled up by the model. A model roll-up
that keeps fewer than half the items the trimmed union would keep is replaced
by that union. If no two memories fit one roll-up request, they are unioned
and trimmed to the allowance. Trimming drops the oldest items of whichever list
is longest for its importance, so references, attempts and facts give way
before decisions, and operator requests, constraints and corrections last.

**Validation and repair.** Every list item must cite only the sources of its
request, and every strong identifier in its text (URL, CVE, UUID, IPv4 address
and port, long hex string, rooted or path-like multi-segment path, file name
with a known extension) must appear whole in the original text of the sources
it cites. For a roll-up, that is the original messages its items cite, never a
derived summary. Identifiers in the free-text summary must appear in some
source. Evidence and artifact IDs must be named by the sources and exist in
the project. An answer that fails any check, is not JSON, or was cut off by the
output limit gets one repair request that names the problems (or asks for a
shorter answer). After that, invalid items are dropped and counted, an
unverified summary identifier becomes `[unverified]`, a cut-off answer keeps
every complete item before the cut, and the rest is used. An answer with items
but no summary (the summary is written last, so a cut-off answer loses it
first) gets one composed from its first operator request and latest current
state, or else its best-ranked item.

**Degraded, not blocked.** If the provider call fails, or neither answer holds
a usable memory, that group's memory is a deterministic extract of the original
messages: each operator request (up to 240 characters), an excerpt of the
latest reply, and the exact identifiers the messages contain, each citing its
message, under a summary that says summarisation failed. After one such
failure the rest of that compaction is deterministic rather than calling a
failing model again. The snapshot is still written `ready`, so the turn
continues. Its `quality` records the outcome: `complete`, `salvaged` (items
dropped; `dropped_items` counts them), or `degraded` (an extract). A degraded
snapshot is served until the next compaction, which asks the model again.
Capacity errors (the current message or a minimal compaction cannot fit the
window) and goal/mission budget errors still fail the request and record a
`failed` snapshot; they need the operator to act.

**Incremental cost.** Each summarised leaf group is also stored as a
`ContextSegment` owned by the session (or mission run), keyed by a digest of its
exact sources, provider profile, model, prompt, objective, and output allowance.
Because groups are formed greedily from the start of an append-only archive,
the next compaction finds the earlier groups unchanged and reuses their
memories. Only new or changed groups (and any roll-up that must compress) are
summarised again. `segment_count` and `reused_segments` on the snapshot show
how much was reused. Segments are derived like snapshots and are deleted with
their owner.

These checks prove structural provenance, identifier faithfulness, and a
bounded request. They cannot prove that a model summary preserved every fact or
the exact meaning of a long source. For consequential details, consult the
original message or artifact.

## Tool history within one uninterrupted turn

`ChatTurnLedger` folds append-only step events to the latest projection of each
step. Each follow-up model call receives the turn's replay, subject to two
bounded transformations:

* **Deterministic checkpoint.** The most recent provider response groups stay
  whole: at most eight. A window of eight groups was a window of eight steps
  until models began batching calls, so it holds eight steps whatever their
  size, and more (batched calls) only while its groups fit a quarter of the
  model's working input capacity (at least 2,000 tokens, counted as the route
  is sent them: each response's reasoning once), never fewer than the newest
  group. Counted in groups alone, five-call batches kept about forty steps out
  of every checkpoint, and they were cleared in place instead of folding into
  receipts. Older completed, failed, or denied steps can enter a
  checkpoint; waiting approval/callback steps stay whole. The checkpoint
  advances after 16 eligible unfolded steps, about 24,000 estimated tokens
  (the same `estimate_tokens` count every request estimate uses), or an
  explicit advance when a request crosses its target. The same checkpoint and replay
  rows remain stable between advances for provider prefix caching. The
  checkpoint (schema `nebula.chat-turn-checkpoint/v3`) contains a digest,
  covered step ranges/count, tool names, and one receipt per step:
  `[number, tool_index, state, did, summary, artifacts, failure]`. `did` is
  the call's main argument (command, path, query, URL and so on), redacted
  and at most 120 characters; `summary` is Core's result summary, at most 200
  characters (empty when it only lists the result's keys), and for a lookup
  (`workspace.read`/`search`, `tool_output.read`/`search`,
  `conversation.search`) also `found` and up to six identifiers its output
  named (codes, paths, hosts, addresses, URLs, ids); `artifacts` are
  the result's artifact references; `failure` is Core's classification of a
  failure and an `arguments_sha256` of the exact failed arguments. The
  receipts are bounded at 3% of the working input capacity, never below
  16 KiB or above 64 KiB (16 KiB up to about a 182,000-token capacity,
  and 64 KiB from about 728,000 input tokens), and never above 15%
  of the working capacity, down to 2 KiB: below about 36,000 tokens the
  16 KiB floor (about 5,400 tokens) was most of an 8K window, and a long
  turn's receipts outgrew the window by themselves (an 8K window's receipts
  now take at most about 1,000 tokens, a dozen or more of the newest). Over
  the bound, older
  successful receipts are dropped first, then failed ones if necessary, and
  `omitted_steps` records the count. There is no separate token cap; the
  stored `token_estimate` is the checkpoint's own estimate. The hash and
  coverage prove which durable steps were folded; **they do not mean their
  individual findings are present in the model request**.
* **Replayed reasoning.** Each replayed routing response carries its reasoning
  back to its route (thinking blocks, `reasoning_details`,
  `reasoning_content`, encrypted reasoning items), and routes count it: a
  DeepSeek turn's eight replayed thoughts cost 1,597 input tokens. The newest
  response always keeps its reasoning (Anthropic and Bedrock reject a tool-use
  step without its thinking). Earlier responses keep theirs until a request
  crosses its target and clearing every earlier result still leaves it above
  the watermark: then every earlier response lets its reasoning go, in the
  same change. A model's thoughts are often its only note of what a cleared
  result held (dropping them first made a DeepSeek chain turn re-read its
  files: 73 tool calls where 39 had done). That is sticky for the rest of the
  turn, as is the drop a refused context retry makes, so it changes the
  request only at those events. A response that lets its reasoning go keeps
  the stamp of the route and model that wrote it, so its calls' own replay
  state still goes back: Gemini 3 validates the thought signature of every
  step in the current turn (natively and as an OpenAI-compatible route's
  `extra_content`). Folded steps carry none. The ledger keeps every thought;
  adapters add their own placeholder where a route needs one (DeepSeek V4's
  empty `reasoning_details`/`reasoning_content`).
* **Older-result clearing.** If the checkpoint plus replay exceeds the target,
  `_with_tool_history` advances the checkpoint and then replaces the oldest
  full results still whole with short receipts, retaining call IDs/batch
  identity and, where available, artifact references, until the request is at
  a **watermark** below the target. The headroom it clears is
  `max(10% of the working input capacity, 8,000 tokens)`, at most half the
  target, and never less than three of the turn's average steps (a routing
  response with its calls and whole results, counted as sent), so each
  crossing buys several steps before the next. A result once cleared stays
  cleared for the rest of the turn (Core recomputes this after a restart), so
  a request changes its earlier bytes only when it crosses the target again,
  not on every step. What the model looked up this turn (`workspace.read`,
  `workspace.search`, `tool_output.read`, `tool_output.search`,
  `conversation.search`) is cleared only after every other older result, since
  a cleared lookup reads as an unanswered one, and a cleared lookup's receipt
  lists what it found the same way. A result is never cleared before an
  answered request has carried it to the model: every result of the newest
  batch, and what Core delivered after it, stays whole while the request fits
  the hard capacity. When only those keep it above the target it goes out once
  as it is, and the next request clears them like any other. A receipt directs the agent to `tool_output.search` or
  `tool_output.read` for the full retained output. If no artifact reference
  exists, a necessary result may require another tool call.
* **New results that do not fit.** When the results the model has yet to see
  exceed the hard capacity with everything else cleared, they are cut to the
  longest common length that fits (`chat.tool_history.truncated`), so short
  results stay whole. A cut result has `output_truncated` and says how to read
  the rest: a page of rows keeps its first rows and moves `next_offset` to the
  first one left out; other output is a `content` excerpt pointing at its
  artifacts, or asking for a smaller part. When nothing useful fits it says so.
  It never asks for the same call again, whose output would not fit either (a
  receipt did, and an 8K turn repeated one call without end). It is replayed as
  cut until it is cleared.
* **Small windows.** On a small window the rest of the request (instructions,
  function declarations, conversation, checkpoint and notes) can fill the room
  below the target by itself, and a crossing cannot clear the headroom. Advancing
  the checkpoint at every such crossing changed the request from the current
  message, which carries the checkpoint, ahead of its whole tool history, at
  nearly every step (16 of 24 steps on a 12K window), and on the smallest
  windows the newest result, the one the model is deciding on, was cleared too.
  Without room for the headroom, a crossing therefore:
  1. keeps the checkpoint where it is while clearing alone can bring the
     request below the target (every earlier result, rather than one more each
     step), so the request changes only from the first result it clears;
  2. otherwise folds every step but the newest into the checkpoint, and must
     then leave room for at least one more step;
  3. otherwise lets the turn's requests run past the target to the input
     capacity, extending each other (`chat.tool_history.capacity_ceiling`),
     and cross there by the same rules, until a crossing finds room for the
     headroom below the target again;
  4. and when the request would cut or clear its newest result, or even at its
     smallest (folded) leaves no room below the capacity for one more step,
     the routing loop compacts the conversation once (`step_room`, below),
     down to the memory and the current message.

  With room for the headroom a crossing advances the checkpoint first, as
  before, so the fold and the clearing are one change. A resumed turn finds
  out again at its next crossing whether it has room.

**Working notes.** Every provider turn with tools is offered `notes.write`,
which replaces the conversation's working notes (markdown, at most 8 KiB): the
assistant's own findings with exact identifiers, decisions and todo list. The
routing instructions ask for them on long or multi-step work. A checkpoint
written during the turn carries the latest notes as `working_notes`, outside
the receipts' byte bound, so notes written by a step that has since folded are
not lost; until then the `notes.write` call itself is replayed with its
arguments. It leaves them out while the current message it rides on already
carries that revision of them (the turn's own notes block, or the one a
mid-turn compaction rebuilt): the same notes twice cost up to 8 KiB. When a turn starts, the conversation's current notes are appended
to the operator's message as a JSON data block, after the message's own
content and before any checkpoint, and stay the same bytes for the whole turn.
Notes that would push the request over hard input capacity are left out of it
and a `chat.working_notes.omitted` diagnostic is recorded. A context-length
recovery rebuild before any tool ran does not re-add them (a mid-turn
compaction does, as they are then); the turn's notes calls and checkpoint
still carry them. The notes are derived memory: they are never placed in the
instructions and never grant permission or prove a tool effect. The context
API returns them as `working_notes` (`content`, `revision`, `updated_at`,
`turn_id`), or null when the assistant has never written notes. They are
deleted with the conversation; a fork starts without them.

This is a bounded replay strategy plus the agent's own notes, not a semantic
summary of the task. A long turn can have complete durable evidence yet lose
an early observation from the model-facing checkpoint and recent tail if the
agent did not note it. The agent must revisit canonical outputs, or rely on
notes that cite them, before drawing a conclusion that depends on them. The
checkpoint does not by itself establish that the final answer is correct or
incorrect.

**Mid-turn conversation compaction.** Clearing shrinks only the tool history.
When a request still cannot fit, Core compacts the *conversation* ahead of it
in the running turn, as it would between turns, rather than stopping the work:
`_compact_mid_turn` reserves everything else the request carries (the
instructions around the conversation, function declarations, the replayed
results, the checkpoint, and the current working notes) plus the same headroom
below the target that clearing leaves. With a calibration below 1 the headroom
also covers what the request's function declarations and tool history count
beyond it (JSON never counts below its estimate), and it lowers the target only
as far as the current message, the memory that will lead the conversation and
the `conversation.search` definition need. (Lowered further, the target was out
of reach, the conversation was compacted to the capacity instead, and an 8K turn
kept two of six earlier exchanges verbatim plus excerpts of the rest.) It then compacts the canonical
conversation afresh into what is left (`_model_context` with
`reuse_snapshot=False`; the input capacity is the goal when even the current
message does not fit the target). The turn's ledger, checkpoint and replay are
sent exactly as before, so no step leaves the request and no tool runs again.
The compacted conversation (with the notes as they are now) becomes the turn's
request from then on: it is recorded in the turn's request snapshot, so later
steps and a resumed turn extend it and keep their prefix cache, and
`chat.context.midturn_compacted` records the event. A tool turn whose older
messages are now served by a snapshot is also offered `conversation.search`.
Compaction usage is charged to the turn's goal like any other compaction. Each
cause is tried once per step:

* **No room for one more step** (`step_room`): the request would clear its
  newest result, the one the model is deciding on, and compacting the
  conversation before the current message frees enough to keep it whole; or,
  even at its smallest (every earlier result cleared, earlier reasoning let
  go, measured as if folded), the request leaves no room below the input
  capacity for one more average step, so the checkpoint would fold at nearly
  every step, and compacting frees at least half a step. What compacting
  frees is that conversation less the memory that replaces it (1.2 times the
  compactor's smallest summary allowance, 1,024 tokens). Tried once per turn,
  when the turn has not compacted mid-turn already, sized by the request at
  its smallest; routing then starts the same step again (see *Small windows*
  above). A compaction that comes back no smaller is discarded
  (`chat.context.midturn_compaction_not_smaller`).

* **Routing that no longer fits** (`context_full`): even with every result
  cleared or cut, the request is over input capacity. After compaction routing starts
  the same step again. When the replayed steps themselves are what no longer
  fits (clearing replaces outputs, not the calls or the reasoning each replays),
  every step but the newest response group folds into the checkpoint
  (`chat.tool_history.folded`), and routing goes on from its receipts and the
  notes. Only when neither makes room does routing stop and the turn answer
  from what it gathered (`chat.routing.context_full`).
* **The final answer.** The synthesis request must fit, or the turn's work is
  lost. The runbook help retrieved after failed steps is dropped first, then
  the conversation is compacted, then every step but the newest, and finally
  that one too, folds into the checkpoint. Only a request whose current
  message, instructions and checkpoint still cannot fit fails, with an
  actionable error that says its tool results are saved.
* **A provider context-length rejection** after tool routing began, when
  clearing could not shrink the request, or cleared it and the provider still
  refused. Every result but the newest stays cleared, and the conversation is
  compacted for one more retry.

For a confirmed provider context-length rejection *before a response delta or
tool effect*, Core may refresh exact model/route limits and retry the canonical
request once. Within a tool turn the first retry clears older results (they
stay cleared for the rest of the turn) and cuts results the model has not seen
to half their size, unless only the newest is unseen and clearing the others
helps, and a request clearing cannot fix, or
a cleared retry the provider refuses too, is retried once more with the
conversation compacted. Completed tool effects are never retried merely because
a provider rejected a later request. A further rejection becomes an actionable
capacity failure.

## Other runtimes and lifecycles

Provider-backed missions use the same `ContextCompactor` for model-facing
dependency context, but their sources and owner are mission run/task records,
not chat messages. The snapshot is scoped to that run. The chat turn checkpoint
algorithm above describes provider-backed chat turns, not every mission call.

Claude, Codex, Grok and other harness chats own their own request assembly,
context limits, compaction, and continuation. Core stores their conversation and
activity for display and recovery, but its provider-chat `_model_context` and
`ChatTurnLedger` rules must not be inferred for the harness's private model
calls. The context endpoint reports `runtime_managed` and unknown capacity
unless the harness supplies authoritative limits. A harness subagent launched
inside a provider turn likewise has its own context boundary; its full output
does not automatically become a verbatim future conversation message.

Claude Code compacts its own conversation, by default only near the model's
full window (about 367k tokens on 400k models), so a long goal, subagent or
Butler check re-sent up to that much on every request. Core starts each Claude
harness turn with `CLAUDE_CODE_AUTO_COMPACT_WINDOW=160000`, so the CLI compacts
within 160k tokens instead. In a replay of a day of prod usage that cut Claude
input by about 40%. The Core host's `NEBULA_CLAUDE_AUTO_COMPACT_WINDOW`
changes it (tokens, at least 100000; `0` leaves the CLI's own window).

Compaction shortens only the conversation. The system prompt and tool
definitions return with every request, so when they alone pass the window the
CLI stops with "Autocompact is thrashing", whatever the agent reads. Core
therefore gives selected MCP servers at most a quarter of the window for full
definitions and offers the larger ones through `tool_catalog.*`
(`attached_servers_on_demand` in `harness_tool_deferral.py`). To diagnose the
error, compare the input tokens of the first request after a
`compact_boundary` with its `postTokens`: a large gap is fixed overhead.

Cancellation, reconnection, and restart do not promote a summary over durable
state. A provider turn with unresolved approval/callback or uncertain command
outcome remains governed by its pending/recovery record; a new turn is blocked
until it is resolved. Forks have separate session identity and lineage; edits
and retractions preserve canonical history while changing the active projection.
Provider/model switches are preflighted against the current session and limits;
a switch that requires compaction needs an explicit confirmation fingerprint.

## Inspecting a suspected loss of context

1. Identify the exact session, turn, provider/model, and whether the call was
   provider-backed or harness-managed. Avoid inferring the model's input from
   the browser transcript alone.
2. Read the canonical message sequence and active retractions. Compare the
   request's saved `last_provider_request` estimate and the provider's
   `reported_input_tokens` with the context endpoint's current estimate; the
   latter is not necessarily the historical request. The session's
   `context_calibration` shows the factor later estimates were scaled by.
3. For conversation compaction, inspect `context_snapshots` for status,
   `quality`, `dropped_items`, `compacted_through`, source IDs/hash, model,
   prompt version, usage, and `segment_count`/`reused_segments`
   (`context_segments` holds the reusable leaf memories). A `degraded` snapshot
   is an extract, not a summary. Check the original covered messages and any
   selected context before trusting a derived memory item.
4. For an uninterrupted turn, inspect `chat_turn_step_events` and
   `chat_turn_checkpoints`, compare covered ranges, `step_count`, `steps`,
   `omitted_steps`, and `working_notes`, then follow tool-call/artifact
   references for the exact outputs. A missing receipt in the model-facing
   checkpoint is distinct from a missing durable result. `chat.tool_history.cleared`
   diagnostics record each clearing event: results cleared then (`count`),
   cleared in that request (`dropped_count`), replayed (`item_count`), and
   the watermark (`limit`). `chat.tool_history.reasoning_dropped` records the
   crossing at which earlier routing responses stopped replaying their
   reasoning: responses let go then (`count`), responses replayed
   (`item_count`), and the watermark (`limit`).
   `chat.tool_history.capacity_ceiling` records a turn whose requests begin to
   run past the target to the input capacity (`limit`) because clearing, even
   after folding, could not bring them below it.
5. Correlate request/turn events with provider errors, retries, and restart
   recovery. Make no correctness claim from checkpoint counts alone; compare
   the answer against the relevant original evidence.

## Code and tests

* `src/nebula/v3/chat.py`: `prepare_async`, `_merge_history`, `_model_context`,
  `_with_tool_history`, `context_status`, runtime-switch preflight, and
  background pre-compaction (`_schedule_precompaction`, `_precompaction_plan`,
  `_settle_precompaction`).
* `src/nebula/v3/context.py`: limit resolution, the compactor prompt and
  sizing, validation/repair/salvage, the extractive fallback, leaf-segment reuse,
  snapshot reuse, and budget accounting.
* `src/nebula/v3/chat_turn_ledger.py`: append-only step reconstruction,
  checkpoint eligibility, contents, and size cap.
* `src/nebula/v3/tool_activity.py`: step briefs and the tool-activity block
  a stored answer carries into later requests.
* `src/nebula/v3/working_notes.py`: `notes.write`, notes storage, and the
  notes data block.
* `src/nebula/v3/domain.py`: durable `ContextSnapshot`, `ContextSegment`,
  `ChatWorkingNotes`, and memory contracts.
* `src/nebula/v3/providers.py`: prompt-cache breakpoints, `prompt_cache_key`,
  and usage normalisation.
* `src/nebula/v3/context_retrieval.py` and `conversation_search.py`: excerpt
  ranking and `conversation.search`.
* `src/nebula/v3/operator_help.py`, `knowledge_rerank.py`, and
  `knowledge_search.py`: reference material relevance and `knowledge.search`;
  `runtime_host_services.py` builds the host index and its reranker.
* `src/nebula/v3/search_allowance.py`: the per-turn search allowance.
* `src/nebula/v3/tool_results.py`: `fit_model_result`, the bound on what one
  tool result carries to the model.
* Focused behavioral coverage: `tests/v3/test_context.py`,
  `test_chat_context_assembly.py`, `test_chat_reference_material.py`,
  `test_prompt_caching.py`, `test_replay_estimates.py`,
  `test_turn_prompt_cache.py`, `test_in_turn_context_pruning.py`,
  `test_recent_window.py`, `test_tool_history_memory.py`,
  `test_midturn_compaction.py`, `test_precompaction.py`,
  `test_context_retrieval.py`, `test_conversation_search.py`,
  `test_search_allowance.py`, `test_operator_help.py`,
  `test_knowledge_rerank.py`, `test_knowledge_search.py`, and
  `test_shared_knowledge.py` (supervisor-mode reranking). These tests prove
  particular contracts, not semantic completeness of a summary; the retention
  eval below measures that.

## Measuring retention

`scripts/context_retention_eval.py` measures what a model still knows after
context management has run, which the contract tests above cannot show. It
plants exact values (ticket codes, paths, ports, names, one later corrected)
in a real conversation, forces compaction and checkpoint folding with a small
configured window, asks for the values back and scores the replies by exact
match; no model judges another.

| Scenario | Exercises | Scored |
| --- | --- | --- |
| `s1` | Sixteen turns of status notes with twelve facts in filler, 12K window: several conversation compactions | Recall of all twelve in one tool-free probe turn (a superseded port answered alone counts as `stale`), then again with tools on (`recall_retry`, for example through `conversation.search`) |
| `s2` | One tool turn following a 32-file `workspace.read` chain, 16K window: result clearing and checkpoint folding | Recall of every file's key; repeated reads and `tool_output.*` re-fetches |
| `s3` | Four files read in turn 1, asked about in later turns | Recall with tools off (what crosses the turn boundary) and with tools on, plus re-fetches |

Each report also records compactions (from the context endpoint, or every
`context_snapshots` row when the store is readable), failed compactions,
snapshot quality with dropped items and reused segments, compaction latency
(the wait before a compacting turn started), sends Core refused before a turn
started (the harness resends up to twice, as an operator would), in-turn
checkpoint rows,
re-reads of planted files and `tool_output.*` re-fetches (separately, those
naming an earlier turn's output), `conversation.search` and `notes.write` calls
and the working notes' size, provider-reported input with cache reads and
writes, the ratio of reported input to Core's estimate and Core's
`estimate_calibration`, cost from Core's model catalog prices, and wall time.
Results are mean (min) across `--repeat` runs with a fixed seed.

Run it only against a scratch Core. It creates projects and provider profiles
and switches its tool-using projects to host execution with approvals off,
so it refuses a Core holding projects it did not create unless
`--allow-existing-data` is passed:

```sh
.venv/bin/python scripts/context_retention_eval.py \
  --serve-from <checkout> --data-dir <fresh dir> --port <free port> \
  --repeat 2 --label <commit> --out <report prefix>
```

`--base-url`/`--token` evaluate a Core that is already running. The default
model is `deepseek/deepseek-v4.1-flash` through an OpenRouter profile with
`secret_ref: env:OPEN_ROUTER_API_KEY`; when that variable is absent, the served
Core starts through `bash -ic` so the shell profile supplies it. The script
prints an upper-bound cost estimate first and stops at `--max-cost-usd`
(default $1). It writes `<prefix>.json` and a Markdown table `<prefix>.md`.

Recall on one model and seed is evidence about that configuration, not a
guarantee: compare builds with the same model, seed, windows, repeat count
and harness (reports record its sha256), and read the per-probe table and
failed turns before trusting a mean. `s2` tends to be all or nothing per run
(the model either keeps its findings or loses them to clearing), so compare it
over at least five repeats (`--scenarios s2 --repeat 5`).
