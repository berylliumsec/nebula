# Nebula documentation

Start with the [main README](../README.md) for an overview and installation options.

## Use Nebula

- [Nebula 3 guide](NEBULA3.md): setup, projects, and core workflows.
- [Headless Core and paired terminal client](CLI.md): run a server and chat from a terminal.
- [Butler push notifications](PUSH-NOTIFICATIONS.md): alerts on the Nebula iPhone app.
- [Linked memory](LINKED_MEMORY.md): memory cards curated from completed goals.
- [Usage scenarios](NEBULA3_USAGE_SCENARIOS.md): recorded examples of work in a project.
- [Automation runtime](AUTOMATION-RUNTIME.md): agent commands, scope, and approvals.
- [Compute memory budgets](MEMORY_BUDGETS.md): host-wide memory limits for commands and jobs.
- [MCP servers](MCP-SERVERS.md): connect external tools.
- [Storage integrations](storage-integrations.md): bring in external storage events.
- [Notebook file index](notebook-file-index.md): attach a SQLite repository inventory to a project.
- [Diagnostics](NEBULA3_DIAGNOSTICS.md): inspect and report problems.
- [Migration from Nebula 2](MIGRATING-2-TO-3.md) and [moving Core to PostgreSQL](postgresql-migration.md).

## Technical reference

- [System architecture](ARCHITECTURE.md): Core, Butler, clients, agents, storage, and integrations.
- [Conversation history and context](CHAT_CONTEXT_LIFECYCLE.md).
- [Assistant tool failures](TOOL_FAILURE_CONTRACT.md).
- [Structured results](STRUCTURED-RESULTS.md).
- [Browser tools operator contract](SECURITY-BROWSER-CONTRACT.md).
- [Code Workbench contract](CODE-WORKBENCH-CONTRACT.md).
- [Workspace provenance for native hooks](WORKSPACE_PROVENANCE.md).

## Design contracts

- [Butler supervisor powers](design/butler-supervisor-powers.md).
- [Butler improvement issues](design/butler-improvement-issues.md).
- [Linked memory design](design/linked-memory.md).
- [Project holds](design/project-holds.md).
- [Rolling Core releases](design/rolling-core-releases.md).
- [Nebula settings assistant](design/nebula-settings-assistant.md).
- [Interface principles](design/interface-principles.md).

## Development and releases

- [Local test policy](TEST_SELECTION.md).
- [Release process](../packaging/RELEASING.md) and [version notes](releases/).

The `design/` directory holds implementation contracts. Some describe planned
work or an older build; use the current guides and release notes for the
version you are running.
