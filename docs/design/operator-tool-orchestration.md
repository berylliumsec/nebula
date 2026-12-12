# Operator tool orchestration

Status: **proposed, not implemented.** Drafted 2026-12-12 from a comparison with
agents that write and refine their own skills. This contract replaces that idea
with tools for Nebula.

Nebula orchestrates; the operator owns the tools. Repeated procedures belong in
operator-owned scripts and MCP servers that do the work exactly and enforce their
own rules. Skills stay short pointers to those tools. Butler notices procedures
that agents keep repeating, proposes tools for them, and runs the work to build
them in the operator's own private repository. Nebula never contains, ships or
publishes the tools.

## Why tools instead of skills

- **A tool enforces rules; prose only asks for them.** "Never start the device
  step directly" or "hold the lab lease for the whole run" holds only if the model
  reads the instruction and obeys it. A tool that selects the method, refuses
  retired paths and holds the lease enforces those rules on every run.
- **Tools work with every runtime.** Native providers and the Codex, Claude and
  Grok harnesses all reach MCP tools. Skill folders differ by runtime (see
  [OpenRouter native harness](openrouter-native-harness.md)), so prose skills are
  the less portable form.
- **Smaller context.** One typed call replaces hundreds of lines of procedure,
  and the result does not depend on how carefully a model reads.
- **Outcomes can be traced.** A failure points to a tool version that can be
  fixed in code, not to a paragraph that may or may not have been followed.

The target shape of a skill is a few lines: when to use the capability, which
tool to call, and which arguments the operator usually chooses. Selection logic,
prohibitions and preflight checks belong in the tool.

## Operator journey

1. **Link a tool source.** In a project's Butler settings, the operator links one
   or more tool sources. A tool source is a project whose workspace is a
   repository the operator owns, such as a private MCP server or a capability
   registry. Linking grants Butler the right to propose tools for that source. It
   does not grant Butler the right to start work there.
2. **Butler proposes.** After a goal completes with evidence, or a recovery case
   closes, Butler reviews that project's finished work for the signals below. Each
   candidate becomes a *tool proposal* stored in Core.
3. **The operator decides.** Butler mode shows proposals next to check-ins. The
   operator approves a proposal, rejects it with a reason, or holds it. Approval
   names the tool source and the runtime for the build.
4. **Nebula orchestrates the build.** Approval starts a goal in the tool source's
   project. The goal's completion criteria are a branch or pull request in that
   repository with a dry-run path, a focused test and a registry or MCP schema
   entry. Butler supervises the goal like any other goal, including holding
   completion for review.
5. **The operator merges.** Nebula never merges, installs or enables an unmerged
   tool. Once the operator merges and the server is refreshed, Butler checks that
   the new tool appears in the MCP catalog and marks the proposal adopted.
6. **The skill shrinks.** Butler proposes replacing the procedure in the linked
   skill with a pointer to the tool, as a diff in the project that owns the skill.
   The operator applies it or declines it. Butler never edits an operator skill in
   place.
7. **Fixes over time.** Turns record which tool and server version ran. When
   failures or recovery cases cluster on one tool version, Butler proposes a
   fix through the same approve, build and merge path.

## Signals Butler looks for

| Signal | Example | Proposal |
| --- | --- | --- |
| Repeated tool sequence | The same ordered shell or MCP calls with varying arguments appear across finished goals | A tool whose input schema covers the varying arguments |
| Procedure-heavy skill | A selected skill is mostly step lists and command templates around one script | Move selection and preflight into the script and expose it as a tool |
| Prohibitions in prose | "Do not call X directly", "only use method Y when Z" | Make the tool refuse the forbidden path |
| Recovery from misuse | A recovery case closed by correcting how the agent ran a procedure | A tool that makes the misuse impossible |
| Re-derived setup | Agents repeatedly rediscover the same environment, lease or topology facts | A read-only status tool |

Signals come only from finished goals and closed recovery cases in projects that
link the tool source. Butler cites the source turns. Transcript claims alone do
not prove a procedure is correct, so the evidence for a proposal is the recorded
tool calls and their results, not the agent's summary.

## Proposal contents

Each proposal holds:

- a stable name and a one-sentence intent;
- a draft input schema and the arguments observed in the source turns;
- an effect class: read-only, local write, external or device effect;
- the procedure text and prohibitions it replaces, quoted with their sources;
- the source goal, turn and recovery-case references;
- acceptance criteria for the build goal: a dry-run mode, a focused test, and
  refusal of every quoted prohibition;
- a deduplication key, so repeated evidence updates an existing proposal instead
  of creating a new one.

## Privacy boundaries

Operator tools are private, and Nebula's own repository is public.

- Core stores references, schemas, quoted evidence and receipts. It does not copy
  tool source code into Core storage, Nebula's repository, the product knowledge
  index or cross-project memory.
- Proposals never go to a public destination. They are not improvement issues and
  are never published through [Butler improvement issues](butler-improvement-issues.md).
- The build goal runs in the tool source's own project, with that project's scope,
  credentials and runtime. Nebula adds no remote, mirror or publication step.
- Lessons saved from a proposal keep only the shape of the procedure, never target
  details, in line with signed-report lessons.
- Rejecting a proposal or unlinking a tool source stops new proposals for it.
  Existing receipts remain for audit.

## State authorities

| State | Authority |
| --- | --- |
| Tool code, tests and release | The operator's tool repository |
| Tool availability and schema | The MCP server, as seen in Core's catalog after refresh |
| Proposal, decision and adoption record | Core |
| Build goal progress and completion | Core goal state, under Butler supervision |
| Skill text | The project that owns the skill |
| Merge and enablement | The operator |

## What Nebula does not do

- Write, vendor or distribute operator tools.
- Merge a pull request, enable a server or select a tool that is not in the
  catalog.
- Edit an operator skill in place, or create a parallel `.nebula` tree.
- Replay a tool call whose effect is uncertain. Device and external effects
  follow the existing rule: possibly applied, never replayed.
- Add rate limits or pauses to proposal review. Containment belongs in Mercury.

## Lifecycle and verification

Proposal states are `proposed`, `held`, `approved`, `building`,
`ready_for_review`, `adopted`, `rejected` and `superseded`. A build goal that
fails returns the proposal to `approved` with the goal's evidence attached.
Adoption requires the tool to appear in a fresh catalog read. The build goal's
own report is not enough.

An implementation must add:

- Core tests for detection on synthetic transcripts, deduplication, state
  changes and the privacy boundaries above;
- a real-Core journey on a disposable LAN Core with a synthetic tool repository:
  link, propose, approve, build, merge, refresh, adopt and the skill-shrink diff;
- Butler settings entries in `ui/src/settingsCatalog.ts` and
  [the settings assistant guide](nebula-settings-assistant.md), with a
  regression check that the assistant can find the tool-source setting;
- a Figma mockup of the proposal list in Butler mode, approved before UI work.

## Open questions

- Should a tool source be linked per project or once Nebula-wide, like `BUTLER.md`?
- How many matching goals should a repeated sequence need before Butler proposes
  it, and should the operator set that number?
- Should Butler propose tools in a capability registry format the operator
  already uses, or only in plain MCP server form?
