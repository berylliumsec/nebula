<div align="center">
  <img src="images/logo.png" alt="Nebula Quiet Lens logo" width="120" height="120">
  <h1>Nebula</h1>
  <p>An agentic harness for authorized security research: scoped targets, Kali and browser tooling, evidence-backed findings, and agents that keep working until the research is done</p>
</div>

![Quiet Lens in an empty Nebula chat, revealing the separate navigation, Session rail, composer, and top menu on hover](docs/images/quiet-lens-blank-tour.gif)

## Acknowledgement

First, I would like to thank Almighty God, who is the source of all knowledge. Without Him, this would not be possible.

> Use Nebula only on systems and networks you own or are explicitly authorized to test.

## What Nebula is for

Nebula runs security research end to end. You define the engagement and its scope, and agents do the work with real tools, under the approvals you set, until there is evidence. It suits:

- **Web application and API assessments.** Agents and analysts share a scope-gated browser, intercepting proxy, Repeater, and crawler.
- **Bug bounty programs.** Keep each program's scope, identities, and traffic in its own Project, run goals across several programs at once, and file findings with evidence attached.
- **Long-running vulnerability research.** Use goals that run for days on your own host, in notebooks, over SSH, or against attached hardware. Agents ask you when a device needs replugging.
- **Assessment delivery.** Go from findings to a signed-off, deterministic PDF report and an integrity-manifested engagement bundle.

Nebula ships no catalogued attack playbooks. Agents use the ordinary programs on a Kali `PATH` or your host, your MCP servers, and your `SKILL.md` methodology, so the harness never limits the research.

## How Nebula works

Each engagement is a **Project**: its scope and rules of engagement, assets, browser sessions, terminals, code, notebooks, evidence, findings, and reports. You give it a **goal**, such as "map the authentication surface of api.example.test" or "triage the crash corpus." Agents work toward the goal with the model or harness you choose, inside the scope, approvals, and budgets you set. Every command, request, and artifact they produce is recorded.

**Butler** watches every goal across your projects. It keeps stalled research moving, reviews completions, and brings you only the decisions that need you. When work is done, Nebula keeps what was learned. Signed reports become lessons, including confirmed CWE patterns without target details, so the next engagement starts from earlier results.

<p align="center">
  <img src="docs/images/nebula-butler-architecture.svg" width="620" alt="Nebula architecture: a host runs Nebula, with optional independent Mercury controls. Butler directs main agents, which coordinate subagents. Operator-provided skills, hooks, and software extend agent work.">
</p>

## Key features

### Scope and rules of engagement

- **Scope as policy, not prose.** Each Project has an allowlist of domains (`*.example.com` covers subdomains, not the apex), CIDRs, TCP ports, and URL entries. It also has an active-from/expires window, prohibited actions, and a **Local only** switch that keeps the Project's model traffic on local models. Scope decisions are deterministic and never made by a model.
- **You choose how strict a Project is.** Each Project sets a network scope mode (**Bounded**, **All destinations**, or **Allow all**) and an approval policy (**Always** approves every command, **On boundary** prompts once before scoped networking, **Never** prompts for nothing). Scope is fully enforced for agents only with **Bounded** and **On boundary** or **Always**. **All destinations**, **Allow all**, or **Never** open container egress and skip Core's scope, time-window, and prohibited-action checks for agent tools.
- **Open by default, for your own systems.** New projects start in Host mode with **Never**, and creating one acknowledges host access. Agents therefore run directly on your machine with no prompts and no scope enforcement, which suits research on your own systems and devices. Before giving agents a third-party target, switch the Project to Docker mode, **Bounded**, and **On boundary** or **Always**.
- **Egress held to scope.** In that configuration, agent sessions start offline. When scoped networking is requested, Core installs the complete domain/CIDR/port boundary in the session's network namespace. A policy DNS resolver refuses unapproved names, blocks alternate resolvers, and fails closed on private, loopback, and DNS-rebinding answers. When the scope expires, the session and its processes are destroyed. Container traffic can also be routed through a Project's OpenVPN profile.
- **High-risk actions need you.** Under **On boundary** or **Always**, credential use and destructive, persistent, and scope-change actions always need approval, and an approval never expands scope.
- **Search without leaking targets.** Unless the Project runs under **Never**, web search refuses queries that name in-scope hosts until you allow that for the Project.

### Agents that operate real tooling

- **Kali, prepared and pinned.** Docker or Podman runs a verified image built from the official Kali rolling image with the `kali-linux-headless` metapackage. It has a generated inventory of its security programs, a non-root worker, a read-only root filesystem, dropped capabilities, and one container per agent session.
- **Host, SSH, notebooks, and code.** Host mode reaches local folders, mounted devices, and host networking. Hosts from your `~/.ssh/config` become per-host command tools. Jupyter notebooks and a Code Workbench with a Python debugger run in the Project workspace.
- **Human terminals beside the agents.** Analysts get Kali terminals with command audit, in the same Project workspace the agents use.
- **Every command has a receipt.** Each command records its SHA-256 hash, image digest, policy and scope revisions, network grant, exit status, and immutable stdout/stderr artifacts. Models receive redacted, bounded results and search the full output when they need it.
- **Passwords agents never see.** Put `{{credential:name}}` in any tool call. Core substitutes the value only in the copy the tool receives and scrubs any echo from results.
- **Target content stays data.** Tool output, hook output, retrieved knowledge, and transcripts are marked as untrusted data in prompts, and memory backed only by web content is held for review.

### Web research suite

- **Scope-gated browser and proxy.** The desktop browser's native intercepting proxy blocks every request until a scope is saved. After that it enforces the saved scope's targets, ports, and time window whatever the approval policy, unless the scope mode is **All destinations** or **Allow all**. It supports a Project CA, HTTP/2, WebSocket frames, and authenticated HTTP or SOCKS5 upstream chaining.
- **Analyst tools.** Target map, bounded crawl, an intercept queue (edit, forward, or drop), Repeater with response history, Decoder, Comparer, token Sequencer, and named browser identities for testing across accounts. Promote any exchange to a candidate finding.
- **The same tools for agents.** Agents drive a separate headless browser through `navigate`, `intercept`, `repeater`, `crawl`, `traffic`, `token_analysis`, `har_export`, and `evidence_from_exchange`. Each request is checked against the Project's scope through Core and fails closed if Core cannot decide. Under **On boundary** or **Always**, state-changing browser actions wait for your approval unless you allow all browser and security actions for the Project.

### Evidence, findings, and reports

- **Evidence with provenance.** Artifacts are SHA-256 content-addressed, and run events are append-only. Redact, blur, crop, or annotate a screenshot while keeping the original.
- **Findings with a lifecycle.** Severity with rationale, CVE and CWE identifiers, affected assets and services, evidence links, and remediation. Status tracks the finding from candidate, validated, and confirmed through accepted risk, false positive, remediated, and retest passed or failed. Confirming a finding requires evidence and a verifier.
- **Reports you can stand behind.** A report moves from draft to review to final. Sign-off is blocked while any included finding is still a candidate or a false positive, and it records who attested and when. PDFs render deterministically and offline, with an evidence index of SHA-256 hashes. AI-drafted summaries carry their provenance.
- **Portable engagements.** Export a `.nebula.zip` bundle with a SHA-256 manifest, or import Nebula 2.x engagements.

### Research that keeps going

- **Butler watches every goal.** Butler follows each goal from the moment it starts, with no tab open. It reviews every meaningful event and decides whether to observe, ask, steer the agent, or bring it to you.
- **Stalled work recovers.** Under a project's Act authority, a blocked goal, a subagent that failed to start, repeated tool failures, or a full disk opens a recovery case. Butler investigates, repairs the agent's setup, and asks it to retry, and it counts a repair only when Core sees the outcome. See [Butler proactive recovery](docs/design/butler-proactive-recovery.md).
- **One check across all engagements.** With a Nebula-wide `BUTLER.md`, Butler reviews every open goal in your Act projects on a schedule. It can resume paused projects, start recovery goals, raise spent budgets, or move a goal to another runtime.
- **Asks you only for what only you can do.** Agents raise typed "Needs you" requests for physical or account steps, such as replugging a device, power-cycling hardware, or attaching a credential. They appear in Butler mode and on your iPhone, and the goal resumes when the request's check passes. See [Butler push notifications](docs/PUSH-NOTIFICATIONS.md).
- **Failover at usage limits.** When Codex or Claude stops at a usage, rate, or credit limit, the chat moves to the other harness and continues. Goals continue after a crash or deployment, and Nebula never replays an action whose outcome is uncertain. See [Harness failover](docs/design/harness-failover.md).
- **Holds and priority.** Hold a project or chosen chats and release exactly what the hold paused. High-priority work goes first wherever work waits for capacity. See [Project holds](docs/design/project-holds.md).

### "Done" needs evidence

- **Cited completion.** An agent completes a goal with a summary and cited evidence. Set a goal to hold completion for review, and "done" becomes a proposal that you or Butler approve or send back.
- **No self-approval.** Butler cannot complete a goal it steered without an independent review. The opt-in closure reviewer runs on a model other than the goal's own and reads the cited files. Open must-dos block completion, and only you can waive one. Agent-written "approved by reviewer" lines are refused. See [Butler supervisor powers](docs/design/butler-supervisor-powers.md).

### Learning from every engagement

- **Signed reports teach.** Signing a report saves a project lesson for each finding it covered and a cross-project lesson for each confirmed CWE, without target details.
- **Linked memory.** Completed goals become short memory cards (decisions, facts, outcomes, constraints, lessons, and open questions) joined by links such as `supersedes` and `contradicts`. Each card quotes its source and takes its weight from who said it. Newer evidence replaces older evidence only when it is at least as strong. Linked memory is off by default and turned on per project. See [Linked memory](docs/LINKED_MEMORY.md).
- **Butler learns your preferences.** Butler saves only what it can quote you saying, checks relevant precedent before acting, and keeps lessons across projects. Review, edit, or delete entries in Memory in the Butler panel.
- **Long engagements that don't forget.** Compaction cites its sources and keeps identifiers exact. Agents can search their own compacted history and keep working notes.
- **Improvement issues.** Butler can draft deduplicated issues about Nebula itself, for GitHub or a trusted MCP issue tool, and publishes them only under a grant you give each destination. See [Butler improvement issues](docs/design/butler-improvement-issues.md).

### Any agent, your methodology

- **Harnesses and providers.** Use Codex, Claude, or Grok as harnesses, with several accounts per vendor, or connect Claude, OpenAI, Gemini, Bedrock, OpenRouter, Ollama, vLLM, and other providers. Keep sensitive engagements on local models with **Local only**.
- **Subagents and agent messaging.** Parallel child agents receive exactly the tools, MCP servers, skills, and knowledge they need and share the goal's budget. Parents and children message each other, and main agents in a project can too. See [Native subagents](docs/design/native-subagents.md).
- **Your tools and instructions.** Import MCP servers from Claude Desktop, Cursor, or VS Code and load their tools on demand. Agents follow `AGENTS.md`, `SKILL.md` skills, and lifecycle hooks that can block a command, and Butler follows your `BUTLER.md`. See [MCP servers](docs/MCP-SERVERS.md).
- **Queue or Send now.** Queue messages while an agent works, or interrupt it with the next one, in chats, Butler mode, and the terminal client.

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

Use Codex, Grok, or Claude as harnesses, or connect Claude, OpenRouter, Ollama, or vLLM as providers. Docker or Podman powers Kali and container-mode automation; Host mode uses the host's filesystem and network after explicit acknowledgement. Optional OpenVPN routes container traffic. [Mercury](https://github.com/berylliumsec/mercury) is a separate project that can add independent host controls when enrolled; Nebula does not depend on it.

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

Start with the [Nebula 3 guide](docs/NEBULA3.md), [system architecture](docs/ARCHITECTURE.md), or [usage scenarios](docs/NEBULA3_USAGE_SCENARIOS.md). For how agents run commands, scoped networking, and approvals, see [Automation runtime](docs/AUTOMATION-RUNTIME.md); for the browser and proxy, see [Browser tools operator contract](docs/SECURITY-BROWSER-CONTRACT.md) and [Intercept and Repeater](docs/design/intercept-repeater-workflow.md). For a full-screen terminal client with live agent progress, direct chats, skills, goals, and Assistant controls, see [Headless Core and paired terminal Assistant](docs/CLI.md). The [documentation index](docs/README.md) groups setup, integrations, troubleshooting, technical reference, and release information.
