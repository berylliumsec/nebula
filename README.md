<div align="center">
  <img src="images/logo.png" alt="Nebula Quiet Lens logo" width="120" height="120">
  <h1>Nebula</h1>
  <p><strong>The supervised harness for long-running security research</strong></p>
  <p>Give Codex, Claude, Grok, or your own models a goal that takes days. One supervisor keeps them moving and checks the work before calling it done.</p>
</div>

![Quiet Lens in an empty Nebula chat, revealing the separate navigation, Session rail, composer, and top menu on hover](docs/images/quiet-lens-blank-tour.gif)

## Acknowledgement

First, I would like to thank Almighty God, who is the source of all knowledge. Without Him, this would not be possible.

> Use Nebula only on systems and networks you own or are explicitly authorized to test.

## How it works

1. **Create a Project** for the engagement. It holds the scope, tools, browser traffic, evidence, findings, and reports.
2. **Give it a goal.** Agents work toward it on the model or harness you choose, within the budgets you set.
3. **Let Butler supervise.** Butler, Nebula's built-in supervisor, follows every goal across your Projects. Depending on the authority you grant, it watches, steers, or repairs stalled work, and it brings you the decisions that need you.
4. **Deliver the result.** Evidence becomes findings, findings become a signed report, and the lessons carry into the next engagement.

It suits web and API assessments, bug bounty programs, and vulnerability research that runs for days on your own host, over SSH, or against attached hardware. Nebula ships no attack playbooks: agents use ordinary security tools, your MCP servers, and your own methodology.

<p align="center">
  <img src="docs/images/nebula-butler-architecture.svg" width="620" alt="Nebula architecture: a host runs Nebula, with optional independent Mercury controls. Butler directs main agents, which coordinate subagents. Operator-provided skills, hooks, and software extend agent work.">
</p>

## Key features

### One supervisor for every goal

- **Repairs, not just alerts.** With **Act** authority, Butler investigates blocked goals and failed subagents, fixes the setup, asks for a retry, and counts the repair only when Core sees it work. New Projects start at **Watch**, which only observes. [Recovery](docs/design/butler-proactive-recovery.md)
- **Standing instructions.** Tell Butler "watch this goal until it writes a report, then send it for review". [Monitors](docs/design/butler-monitors.md)
- **Asks when it needs you.** Agents raise "Needs you" requests, such as replugging a device, and the goal resumes when the request is settled. Night mode stops Butler waiting on you while you sleep.
- **One board.** See goals across Projects, set priorities, and hold work, then release exactly what you paused. [Holds](docs/design/project-holds.md)

### "Done" gets checked

- **Evidence required.** An agent must cite evidence to complete a goal. You can hold completion until you or Butler approve it.
- **Independent review.** An optional reviewer judges the work in a fresh session, and its open must-dos block completion. Butler can't approve a goal it steered without that review. [Closure review](docs/design/butler-supervisor-powers.md)
- **Your own gate.** Add a [lifecycle hook](docs/design/nebula-settings-assistant.md), such as a test script, that must pass before an agent's answer or goal completion is accepted.

### Any agent, one control layer

- **Your choice of engine.** Use Codex, Claude, and Grok harnesses with several accounts each, or more than 20 provider types, including OpenAI, Anthropic, Gemini, Bedrock, OpenRouter, Ollama, and vLLM. **Local only** keeps a Project on local models.
- **The right model for each stage.** Run recon on one model and validation on another. With stage routing on, a goal whose account runs out moves to the same model on another listed account, then to the fallback you chose. Other Codex and Claude chats can continue on another Claude account. [Routing](docs/design/goal-runtime-routing.md) · [Failover](docs/design/harness-failover.md)
- **Parallel subagents.** Limit each one to the tools, MCP servers, and skills it needs. [Subagents](docs/design/native-subagents.md)
- **Built for long runs.** Context is compacted while full tool output stays searchable. Goals continue after a crash, and Nebula doesn't replay actions whose outcome is uncertain.
- **Extensible.** Bring `AGENTS.md`, `SKILL.md` skills, hooks, and [MCP servers](docs/MCP-SERVERS.md) from Claude Desktop, Cursor, or VS Code.

### A full security workbench

- **Real tools.** Agents work in a hardened Kali container, on your host, or over SSH, with notebooks and a code debugger. You get your own Kali terminals beside them.
- **Web testing.** Both you and your agents can crawl, intercept, repeat, and analyze traffic. The desktop app adds a native intercepting proxy. [Browser tools](docs/SECURITY-BROWSER-CONTRACT.md)
- **Enforced scope.** In the [locked-down setup](#before-you-test-someone-elses-systems), containers can reach only approved domains, networks, and ports. [Automation runtime](docs/AUTOMATION-RUNTIME.md)
- **Passwords agents never see.** Agents write `{{credential:name}}`, and Core fills in the value only when its tool runs.

### From evidence to report

- **A receipt for every command Core runs for an agent.** It records the hash, policy, network access, exit status, and full output.
- **Findings with proof.** Confirming a finding requires evidence and a verifier.
- **Signed reports.** Use your own template, sign off, and export a PDF with evidence hashes or a portable engagement bundle.
- **Lessons that carry over.** Signed reports teach Butler what was confirmed, without target details in cross-project lessons. Optional [linked memory](docs/LINKED_MEMORY.md) carries facts and decisions between goals in a Project.

### Work from anywhere

Use the Linux desktop app, a paired browser, or the [`nebula-chat` terminal client](docs/CLI.md). The [iPhone app](ios/README.md), which you build with Xcode, opens Butler and can receive [push alerts](docs/PUSH-NOTIFICATIONS.md).

## Before you test someone else's systems

**New Projects are open by default.** Agents run directly on your host as your user, with no prompts and no scope enforcement. That suits research on your own machines.

For a third-party target, set all three in **Project policy and network scope**:

| Setting | Choose |
| --- | --- |
| Execution mode | **Docker** |
| Network scope | **Bounded** |
| Approval policy | **On boundary** or **Always** |

Your own Kali terminals are not limited by Project scope. [Mercury](https://github.com/berylliumsec/mercury), a separate project, can add independent host controls.

## Install

Nebula runs on Linux x86_64. Install it from the [signed APT repository](https://berylliumsec.github.io/nebula-apt/), or download a [DEB or AppImage](https://github.com/BerylliumSec/nebula/releases). Back up engagement data before upgrading.

- **For Host mode,** enable the command runner included in the DEB. Host commands are held until it runs. [Details](docs/MEMORY_BUDGETS.md#protected-local-runner-for-host-commands)

  ```console
  sudo systemctl enable --now nebula-memory-runner@$USER
  ```

- **For Docker mode and Kali terminals,** install Docker or Podman.

Then connect a model or harness in Settings and select the Nebula logo to **ask Butler** how to get started.

### Voice

Talk to Butler instead of typing. Voice needs an OpenAI API key, either on an enabled OpenAI provider in Settings or as `OPENAI_API_KEY` on the Nebula host; Codex access doesn't provide one. Your device exchanges audio directly with OpenAI, and sessions incur API charges. Voice pauses after 20 seconds of quiet by default.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/butler-voice-sample.png">
  <img src="docs/images/butler-voice-sample.gif" width="100%" alt="Butler Voice in an illustrative Northstar API Review project: the listening orb moves as an operator asks it to start an authentication review, then Butler replies and the new assistant appears in Project work.">
</picture>

<p><sub>Illustrative sample project. This GIF is silent; Butler speaks in an active Voice session.</sub></p>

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

See [.env.example](.env.example) for launch configuration.

## Documentation

- [Nebula 3 guide](docs/NEBULA3.md): setup and core workflows
- [System architecture](docs/ARCHITECTURE.md): how the parts fit together
- [Headless Core and terminal client](docs/CLI.md): run Nebula on a server
- [Documentation index](docs/README.md): everything else
