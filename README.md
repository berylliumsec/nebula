<div align="center">
  <img src="images/logo.png" alt="Nebula Quiet Lens logo" width="120" height="120">
  <h1>Nebula</h1>
  <p>Cybersecurity harness that supervises its own agents and learns from every engagement</p>
</div>

![Quiet Lens in an empty Nebula chat, revealing the separate navigation, Session rail, composer, and top menu on hover](docs/images/quiet-lens-blank-tour.gif)

## Acknowledgement

First, I would like to thank Almighty God, who is the source of all knowledge. Without Him, this would not be possible.

> Use Nebula only on systems and networks you own or are explicitly authorized to test.

## How Nebula works

You give a Project a **goal**. Agents work toward it with the model or harness you choose, inside the scope, approvals, and budgets you set. **Butler** watches every goal across your projects, keeps stalled work moving, reviews completions, and brings you only the decisions that need you. As goals complete, Nebula keeps what was learned, so later work in the project starts from earlier decisions and lessons. Butler can also file the defects it finds in Nebula itself as issues.

<p align="center">
  <img src="docs/images/nebula-butler-architecture.svg" width="620" alt="Nebula architecture: a host runs Nebula, with optional independent Mercury controls. Butler directs main agents, which coordinate subagents. Operator-provided skills, hooks, and software extend agent work.">
</p>

## Key features

### Butler keeps every goal moving

- **Watches every goal.** Butler follows each goal from the moment it starts, with no tab open, reviews every meaningful event, and decides whether to observe, ask, steer the agent, or bring it to you.
- **Recovers stalled work itself.** Under a project's Act authority, a blocked goal, a subagent that failed to start, repeated tool failures, or a full disk opens a recovery case. Butler investigates in its own chat, repairs the agent's setup, and asks it to retry, and it counts a repair only when Core sees the outcome. See [Butler proactive recovery](docs/design/butler-proactive-recovery.md).
- **One check across all your projects.** With a Nebula-wide `BUTLER.md`, Butler reviews every open goal in your Act projects on a schedule. It can resume paused projects, start recovery goals, raise spent budgets, or move a goal to another runtime, and it posts one summary per check to your Butler chat.
- **Nothing sits idle for hours.** A supervisor note that stops work must say when it ends, so a stale stop cannot strand a goal. A goal that goes quiet is reminded, inside its own turn, to post a check-in.
- **Asks you only for what only you can do.** Agents raise typed "Needs you" requests for physical or account steps, such as replugging a device or attaching a credential. They appear at the top of Butler mode and on your iPhone, and the goal resumes when the request's check passes. See [Butler push notifications](docs/PUSH-NOTIFICATIONS.md).
- **Holds and priority.** Hold a project or chosen chats and release exactly what the hold paused. High-priority work goes first wherever work waits for capacity. See [Project holds](docs/design/project-holds.md).

### Completion you can trust

- **"Done" needs evidence.** An agent completes a goal with a summary and cited evidence. Set a goal to hold completion for review, and "done" becomes a proposal that you or Butler approve or send back.
- **No self-approval.** Butler cannot complete a goal it steered without an independent review. The opt-in closure reviewer runs on a model other than the goal's own and reads the cited files. Open must-dos block completion, and only you can waive one. Agent-written "approved by reviewer" lines are refused. See [Butler supervisor powers](docs/design/butler-supervisor-powers.md).

### Learning from every engagement

- **Linked memory.** Completed goals become short memory cards: decisions, facts, outcomes, constraints, lessons, and open questions, joined by links such as `supersedes` and `contradicts`. Each card quotes its source verbatim and takes its weight from who said it. Cards backed only by web content are held for review, and newer evidence replaces older evidence only when it is at least as strong. Run it in `shadow` first, then `inject` up to three matching cards into later turns. Curation runs in the background and yields to live work. It is off by default and turned on per project. See [Linked memory](docs/LINKED_MEMORY.md).
- **Butler learns your preferences.** Butler saves only what it can quote you saying, checks relevant precedent before acting, and keeps lessons across projects. Review, edit, or delete entries in Memory in the Butler panel.
- **Signed reports teach.** Signing a report saves a project lesson for each finding it covered and a cross-project lesson for each confirmed CWE, without target details.
- **Long chats that don't forget.** Compaction cites its sources and keeps identifiers exact, agents can search their own compacted history and keep working notes, and a local reranker decides which project knowledge is relevant before anything is attached.
- **Improvement issues.** Butler can draft deduplicated issues from a project's finished messages and incidents for GitHub or a trusted MCP issue tool, published only under a grant you give each destination. See [Butler improvement issues](docs/design/butler-improvement-issues.md).

### Any agent, always working

- **Harnesses and providers.** Use Codex, Claude, or Grok as harnesses, with several accounts per vendor, or connect Claude, OpenAI, Gemini, Bedrock, OpenRouter, Ollama, vLLM, and other providers.
- **Failover at usage limits.** When Codex or Claude stops at a usage, rate, or credit limit, the chat moves to the other harness and continues. Harness goals also continue after a crash or deployment, and Nebula never replays an action whose outcome is uncertain. See [Harness failover](docs/design/harness-failover.md).
- **Subagents and agent messaging.** Parallel child agents receive exactly the tools, MCP servers, skills, and knowledge they need and share the goal's budget. Parents and children message each other, and main agents in a project can too. See [Native subagents](docs/design/native-subagents.md).
- **Saved passwords agents never see.** Put `{{credential:name}}` in any tool call. Core substitutes the value only in the copy the tool receives and scrubs any echo from results.
- **Queue or Send now.** Queue messages while an agent works, or interrupt it with the next one, in chats, Butler mode, and the terminal client.
- **Your tools and instructions.** Import MCP servers from Claude Desktop, Cursor, or VS Code and load their tools on demand. Agents follow `AGENTS.md`, `SKILL.md` skills, lifecycle hooks that can block a command, and Butler follows your `BUTLER.md`. See [MCP servers](docs/MCP-SERVERS.md).

### The engagement workbench

- **One Project per engagement.** Keep assets, browser sessions, Kali terminals, code, notebooks, files, notes, findings, and reports together.
- **Security browser and interception.** The desktop browser captures only once scope is loaded. Intercept and edit requests, and replay them in Repeater.
- **Kali tools and scoped egress.** Run container commands with Docker or Podman, limit their network to scope, and optionally route it through a Project-selected OpenVPN profile.
- **Evidence through reporting.** Preserve hashed artifacts and execution provenance, link evidence to findings, sign off a report revision, and export PDF reports.

### Wherever you are

- **Butler mode.** One board of goal chats across projects with a Needs-you strip, chat briefs, and parallel Butler threads. Hold chats, set priority, and resume idle goals together.
- **iPhone, Voice, and terminal.** The Nebula iPhone app opens into Butler mode with push alerts, Voice lets you talk to Butler, and the [`nebula-chat` terminal client](docs/CLI.md) drives a headless Core.
- **Usage and credits.** See each vendor's reported limits and balances, separate from Nebula's own token counts.

## Butler

<img src="ui/public/nebula-logo.svg" alt="Nebula logo used to open Butler" width="23" height="36">

**Not sure how to get started? Ask Butler.** Select the Nebula logo in the header or mobile navigation, then chat or start Voice.

With a configured model or harness, Butler can answer questions, review the selected project's chats and goals, start or steer work, and manage settings and approvals. Each project grants Butler Watch, Steer, specific Delegate actions, or Act, which lets Butler investigate and repair stalled goals on its own. Butler can delegate to its own subagents, including harnesses. It shows delegated work separately from main agents; to redirect a child, ask Butler to guide its parent agent.

A fresh Core starts with empty Butler memory. Entries are kept in Core's database across app updates, and the Chroma search index can be rebuilt from them.

### Voice

GPT-Live listens and speaks in Voice mode, while the Core Butler runs the tools, owns the saved conversation, and continues oversight when Voice is off. Voice needs a direct OpenAI API key: add an enabled OpenAI provider with a key in Nebula Settings, or set `OPENAI_API_KEY` on the Nebula host. The key stays on the host, your device exchanges audio with OpenAI over WebRTC, and sessions incur OpenAI API charges. Codex access does not provide the key. See [OpenAI's GPT-Live WebRTC setup](https://developers.openai.com/api/docs/guides/voice-webrtc#before-you-start).

Voice pauses after 20 seconds of quiet by default; change this Core-wide timeout in Butler settings. Pausing ends the paid session, and **Resume Voice** starts a new one. Voice does not yet speak unsolicited alerts.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/butler-voice-sample.png">
  <img src="docs/images/butler-voice-sample.gif" width="100%" alt="Butler Voice in an illustrative Northstar API Review project: the listening orb moves as an operator asks it to start an authentication review, then Butler replies and the new assistant appears in Project work.">
</picture>

<p><sub>Illustrative sample project. This GIF is silent; Butler speaks in an active Voice session.</sub></p>

## Models, harnesses, and runtimes

Use Codex, Grok, or Claude as harnesses, or connect Claude, OpenRouter, Ollama, or vLLM as providers. Docker or Podman powers Kali and container-mode automation; Host mode uses the host's filesystem and network after explicit acknowledgement. Optional OpenVPN routes container traffic, while [Mercury](https://github.com/berylliumsec/mercury) can add independent controls when enrolled.

## Install

The Linux x86_64 preview is available through the [signed APT repository](https://berylliumsec.github.io/nebula-apt/) or as a [DEB or AppImage](https://github.com/BerylliumSec/nebula/releases). Back up engagement data before upgrading.

## From source

Install Python 3.11–3.13, Poetry 2.1.3, Node.js 20 with npm, Rust, and the [Tauri prerequisites](https://v2.tauri.app/start/prerequisites/), then run:

```console
git clone https://github.com/BerylliumSec/nebula.git
cd nebula
poetry install --with dev
poetry run playwright install chromium
npm --prefix ui ci
npm --prefix ui run dev:desktop
```

Core defaults to 60 provider slots and 58 background slots; set
`NEBULA_PROVIDER_CONCURRENCY` and `NEBULA_BACKGROUND_CONCURRENCY` to override
them. See [.env.example](.env.example) for launch configuration. After startup,
authenticated `GET /api/v1/host-pressure` reports effective limits and the
saved/effective pressure thresholds shown in Settings → Setup → Host pressure.

## Documentation

Start with the [Nebula 3 guide](docs/NEBULA3.md), [system architecture](docs/ARCHITECTURE.md), or [usage scenarios](docs/NEBULA3_USAGE_SCENARIOS.md). For a full-screen terminal client with live agent progress, direct chats, skills, goals, and Assistant controls, see [Headless Core and paired terminal Assistant](docs/CLI.md). The [documentation index](docs/README.md) groups setup, integrations, troubleshooting, technical reference, and release information.
