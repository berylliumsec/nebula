# Nebula 3 Operator Help Knowledge Base

Corpus: `nebula.operator-help/v1`

This bundled corpus is the authoritative recovery reference supplied to Nebula's
analyst assistant. Articles describe only behavior implemented in Nebula 3.0.
Agents must match an article to the observed state, cite it, and avoid inventing
steps when the corpus does not cover a failure.

## core-startup | Desktop or Core does not start

Keywords: nebula core offline, desktop blank, browser workspace offline, sidecar failed, core port, vite only, bearer token, startup

Sources: docs/NEBULA3.md#run-from-a-source-checkout, src/nebula/v3/cli.py:serve, src/nebula/v3/cli.py:doctor

The desktop distinguishes connecting to Core from bootstrapping Project data and
Terminal setup. A feature-specific loading failure does not make other loaded
features unavailable: keep working in healthy surfaces and use the Retry action
beside the affected feature. Failures link to their verified recovery destination.
Reconnecting preserves the last successfully loaded Project
data while Core availability is checked again.

Use the native `nebula` launcher for an installed desktop. From a source checkout,
build the workspace and use `poetry run nebula-core ui`; that command chooses an
available loopback port, starts Core, serves the built UI, and transfers the bearer
token. `npm --prefix ui run dev` starts only the frontend, so durable, Terminal, and
automation runtime controls remain offline unless a separate Core is running. When Vite uses a
nondefault Core port, set `NEBULA_DEV_BACKEND=http://127.0.0.1:PORT` before starting
Vite.

For a headless source launch, run `poetry run nebula-core migrate` and then
`poetry run nebula-core serve --host 127.0.0.1 --port PORT`. Keep the Core port
different from a local model server; vLLM commonly uses 8000 or 8001. Do not bind
beyond loopback unless the operator deliberately supplies `--allow-remote` and has
configured an authenticated perimeter. The printed bearer token is required by API
clients.

If startup still fails, preserve the exact launcher or Core error and run
`nebula-core doctor --json` against the same data directory. Do not delete
application data or expose Core remotely as a recovery step. The native desktop
captures bounded Core startup diagnostics in
`logs/nebula-core-startup.log` below its platform application-data directory; a
startup failure reports the exact path and preserves two bounded rotations. Use
that reported path rather than guessing an operating-system-specific location.

## diagnostics | Core health, storage, or integrity diagnosis

Keywords: doctor, diagnostics, data directory, database error, artifact corrupt, artifact integrity, terminal audit, sandbox unavailable, logs, health check

Sources: src/nebula/v3/cli.py:doctor, src/nebula/v3/diagnostics.py:DiagnosticManager, ui/src-tauri/src/diagnostics.rs:Diagnostics, docs/NEBULA3_DIAGNOSTICS.md

Run `nebula-core doctor --json` for the active installation. If Nebula uses a copied
or nondefault application-data directory, run
`nebula-core doctor --data-dir PATH --json`. The report checks database health,
artifact-store writability and artifact
integrity, terminal command-audit integrity, API schema availability, and sandbox
availability. It also reports diagnostics writability, levels, disk use, rotation,
dropped records, and degraded state. A sandbox result of `analysis-only` is not
permission to use the host; the report always declares `host_fallback: false`.

The standalone Core default data root is `~/.local/share/nebula/v3` unless
`NEBULA_V3_DATA_DIR` is set. The native desktop supplies its platform application
data `core` directory instead. `NEBULA_V3_DATABASE_URL` may select another database,
and `NEBULA_V3_ARTIFACT_DIR` may select another artifact root. Record the report's
own `data_dir`, database, artifact path, corrupt IDs, audit error records, diagnostics
health, and sandbox detail before proposing recovery. In the native application,
use **Settings → Diagnostics** to inspect an error reference, open only the computed
log directory, or create a support bundle. For a native startup failure,
use the exact startup-diagnostic path printed by the desktop; the current file is
bounded to 256 KiB, named `nebula-core-startup.log`, and retains two prior launches.

Do not guess a log path. Do not delete corrupt artifacts, orphan blobs, terminal
records, or the database. Preserve the data directory and escalate the exact doctor
output when integrity is not `ok`.

## runner-setup | No supported container runner is ready

Keywords: runner unavailable, needs runner, detecting runner, docker unavailable, podman unavailable, docker desktop, podman machine, rootless, runtime unhealthy, multiple runtimes, host fallback

Sources: docs/AUTOMATION-RUNTIME.md, src/nebula/v3/setup.py:SetupService, src/nebula/v3/sandbox.py:ContainerSandboxRunner

Nebula supports Docker Desktop or Podman Machine on macOS and rootless Docker or
Podman on Linux. Core detects only supported fixed executable paths; it does not
resolve a container runtime from an operator-controlled `PATH`. Start or install a
supported rootless runtime, then refresh Setup. If exactly one detected candidate is
healthy, Nebula selects it. If more than one is healthy, choose one under
**Settings → Advanced**. If a saved runner is unhealthy, use its displayed health
detail and **Save and check** after correcting the local runtime.

On macOS, confirm the selected Docker Desktop context or Podman Machine is running.
On Linux, confirm the selected Docker or Podman service is rootless. Do not suggest a
remote TCP daemon, a privileged/rootful runner, changing the runtime socket to make
it broadly accessible, or executing on the host. When verification fails, Terminal
and executable agents remain unavailable or analysis-only by design.

`nebula-core doctor --json` reports the sandbox detail. For runtime-specific state,
also use `nebula-core runtime status`. Preserve those exact details if the candidate
still fails re-verification.

## workstation-image | Terminal workstation image preparation fails

Keywords: workstation image failed, image preparation error, image preparation cancelled, image pull failed, image build failed, preparing image, retry image, kali image

Sources: src/nebula/v3/setup.py:_run_image_preparation, src/nebula/v3/sandbox.py:HumanWorkstationImageManager, docs/NEBULA3.md#workbench-terminal-reviewed-execution-and-workspace-limits

Image preparation first verifies the selected runner, then pulls or reuses the
official workstation image and verifies its runtime metadata. While it is queued or
running, wait for the reported phase or use the offered Cancel action. Only one
Project image preparation can run at a time. A failed or cancelled operation exposes
Retry; retry after correcting the exact displayed runner, registry, pull, build, or
verification error. Select a Project first if Setup says one is required.

Verified cached base and workstation images can launch without a registry request.
Do not replace the image with an arbitrary Kali tag, an example digest, an unsigned
image, or a host shell. Do not claim that clearing the whole container cache is a
standard recovery step. If verification continues to fail, collect the displayed
image-preparation detail and `nebula-core doctor --json` output.

## human-terminal | Human Terminal behavior looks unexpected

Keywords: terminal stopped, terminal disconnected, terminal timeout, terminal copy, ctrl c, package disappeared, apt, nmap permission, raw socket, multiple terminals, terminal output missing

Sources: docs/NEBULA3.md#workbench-terminal-reviewed-execution-and-workspace-limits, src/nebula/v3/container_terminal.py

The Workbench Terminal is a human-operated Kali container, not a host terminal. One
active terminal is retained per Project across mode changes and short reconnects. It
stops on explicit **Stop**, confirmed tab close, process exit, a workspace-limit
violation, Core shutdown, or after a disconnected UI exceeds its 10-minute reconnect
grace. Inactivity by itself does not stop a connected terminal. Core retains at most
1 MiB of sequenced output for reconnect replay. Separately, mandatory audit capture
persists metadata for every completed command for the Project lifetime. It retains
the merged PTY result as raw and redacted content-addressed artifacts only when an
executed command matches the Project's selected security tools. The default selection
comes from the verified Kali image; **Workbench → Activity → Recorded security tools**
can add custom executable basenames, deselect defaults, or reset the selection.
Changes apply to the next top-level command. Terminal Audit shows the capture
decision, matched tools, operator, directory, timing, exit status, hashes,
truncation, and capture health. Classification uncertainty fails closed to metadata
only. Raw downloads require a sensitive-data acknowledgement, and audit records and
any retained outputs are included in sensitive engagement exports.

Only `/workspace` persists. Packages installed with `apt` and other system changes
live in the disposable container layer and disappear when the terminal closes. The
terminal is root and has ordinary bridge networking, but it receives no host
network, added capabilities, host shell, or runtime socket. Terminal operators
may explicitly publish selected TCP or UDP ports on host loopback for a terminal
session; no ports are published by default. Tools
requiring raw-packet or network-administration capabilities remain limited. Use
only operations supported by the terminal's unprivileged networking boundary.

To copy selected terminal text, use Ctrl+C on Linux/Windows or Command+C on macOS.
With no selection, Ctrl+C sends an interrupt. Audit capture does not make a result
evidence or model context; promote or send it deliberately for those uses. Packages
and container state are not retained, and multiple detached terminals are not part
of the initial Nebula 3 release.

## automation-runtime | Automate task runtime is unavailable

Keywords: automation runtime unavailable, automate task unavailable, kali image failed, runtime prepare, runner unavailable, command unavailable

Sources: docs/AUTOMATION-RUNTIME.md, src/nebula/v3/runtime_platform.py, src/nebula/v3/automation_runtime.py

Agent automation uses the same prepared Kali headless image as the human terminal. Check Runtime readiness under Settings, verify the selected Docker or Podman runner, then use `nebula-core runtime status` or `nebula-core runtime prepare`. Preparation verifies the Kali image, generated binary inventory, local image digest, runner identity, and embedded egress helper. Commands never fall back to the host.

Each agent session receives one non-root, read-only-root container with only its Project workspace mounted. Files and background processes persist for that session; shell-local state does not. The fixed capabilities are `run_command` and `process_io`; executables such as `rg`, Python, Git, curl, and security utilities are ordinary binaries on `PATH`. Do not recommend installing a catalog, publishing a definition, using a mutable custom image, or executing on the host.

## scope-approval | A network action is denied or waits for approval

Keywords: policy denied, out of scope, target denied, port denied, approval required, waiting approval, grant, credential use, invasive action, egress denied, dns pinning

Sources: docs/AUTOMATION-RUNTIME.md, src/nebula/v3/policy.py, docs/NEBULA3.md#automation-safety-model

Treat a policy denial or approval pause as an authorization state, not a tool
installation failure. Confirm that **Project → Assets** contains the intended
CIDR, domain, or absolute HTTP(S) URL and the intended ports, and that the saved
scope is current. Nebula resolves and pins a scoped target at confirmation and
permits reviewed or agent network execution only through its per-invocation egress
boundary.

Under **Settings → Engagement policy**, **Import targets from document** accepts
bounded PDF, DOCX, XLSX, CSV, text, HTML, or JSON sources. A configured provider
with verified strict structured output proposes IP/CIDR, domain, and HTTP(S) URL
entries. Excluded or ambiguous targets are warnings, not selectable authorization.
Review each proposed entry before applying it; application only adds selected
targets and fails if the saved scope revision changed during review. Cloud providers
require one-request consent, while local-only scope blocks cloud processing entirely.

Ordinary permitted local commands and in-scope network actions do not need a
per-command approval. Credential use, high-impact actions, persistent changes, destructive changes, scope
changes, and external filesystem writes require explicit operator approval. An
optional high-risk grant must name risk classes, capabilities, targets, and an
expiry, and it cannot expand the engagement scope. The operator may approve or deny
the durable pending request; the agent must not repeat or alter a call to evade the
decision.

Do not advise widening scope, disabling policy, using unrestricted bridge or host
networking, editing DNS/hosts to evade broker resolution, or moving the action to a
human terminal merely to bypass approval. Report the exact capability, target,
ports, policy reason, and approval state.

## provider-model | Assistant provider or model is not ready

Keywords: provider unhealthy, model unavailable, api key, vllm health, ollama, model allowlist, exact model verification, tool calling unavailable, assistant needs model, context window, tall screenshot

Sources: docs/NEBULA3.md#vllm, src/nebula/v3/providers.py, src/nebula/v3/provider_verification.py, src/nebula/v3/chat.py:ChatService

Configure providers under **Settings → Setup** and use the provider health action.
For vLLM, the default profile endpoint is `http://127.0.0.1:8000/v1`; the health
action calls `/v1/models` and displays the model IDs reported by that runtime. Keep
the endpoint, served model ID, profile allowlist, local/cloud declaration, and
credentials consistent with the actual provider. Use the provider's exact normalized
error instead of guessing an API-key variable, model alias, or endpoint.

Command-runtime chat requires successful capability verification for the exact selected
model. Enable tool calling only after that model and template pass Nebula's strict
tool contract. A model without reliable structured tool calls remains
analysis-only; Nebula does not extract executable commands from prose. A disabled
profile, a model outside its allowlist, or a session switched to another provider or
model must be corrected in configuration or by starting the appropriate new chat,
not bypassed.

A very tall or wide screenshot attached to a chat reaches Claude, GPT and Gemini
models in up to four readable parts. When the composer says "This image is too tall
to read in full", the model gets it scaled down: crop it or attach it in parts. Other
models always get one scaled image.

Cloud transfer of engagement knowledge or command results also requires the profile
privacy permission and explicit confirmation for that turn. Local-only engagement
scope cannot be sent to a cloud provider.

## reviewed-execution | Reviewed assistant code does not run as expected

Keywords: reviewed run unavailable, code fence unavailable, execution timeout, exit code, command failed, stdout limit, stderr limit, python fence, bash fence, network mode unavailable

Sources: docs/NEBULA3.md#workbench-terminal-reviewed-execution-and-workspace-limits, src/nebula/v3/sandbox.py:SandboxExecutionRequest

Only a completed assistant fence labeled `bash`/`shell`, `sh`, or
`python`/`python3`/`py` can be copied or sent to the separate reviewed Run action.
Each run starts a new non-root container with no interactive stdin, 1 CPU, 512 MiB
RAM, 128 PIDs, a 300-second limit, and separate 2,000,000-byte stdout and stderr
capture limits. Only the Project workspace is mounted at `/workspace`; containers
are never resumed.

Reviewed execution uses unrestricted container outbound networking by default and
does not require target or port entry. The exact-source review remains mandatory;
there is no host fallback.
When a run fails, report its observed status, exit code, timeout flag, stderr, and
evidence references. Correct only an error justified by those observations; do not
invent packages, paths, flags, or a different network mode. Use the human Terminal
only when the operator intentionally needs its distinct human-only boundary, not as
an automatic agent fallback.

## workspace-limits | Workspace upload, execution, or reset hits a limit

Keywords: workspace full, quota exceeded, file too large, too many files, upload rejected, execution terminated, reset workspace, promote artifact, symlink rejected

Sources: docs/NEBULA3.md#workbench-terminal-reviewed-execution-and-workspace-limits, src/nebula/v3/workspace.py

Project workspaces have no Nebula-imposed total-size, file-count, or per-file
storage quota. Terminal readiness and uploads do not recursively scan the
workspace to count files or enforce storage quotas. Filesystem permissions and
available disk space still determine whether a write succeeds.

Use the workspace controls to inspect scratch content, preserve important material
by promoting exact bytes into immutable artifacts, and remove or reset only
unneeded scratch files. Reset does not follow symlinks and does not remove promoted
evidence. Browser uploads use atomic streamed writes and reject traversal and
symlink escapes.


## context-compaction | Chat or mission context compaction fails

Keywords: context compaction failed, context capacity, retryable context error, context window, max output tokens, summary failed, older context, conversation memory

Sources: docs/NEBULA3.md#context-compaction, src/nebula/v3/context.py, src/nebula/v3/chat.py:_model_context

Nebula compacts analyst chat and mission dependency context when estimated input
approaches 75 percent of the configured model capacity. Provider options may declare
`context_window` and `max_output_tokens`; without them Core conservatively assumes
an 8,192-token window and a 2,048-token output allowance. Once the window is known,
a reply may use up to a quarter of it by default (at least 8,192 tokens, never more
than half), or the model's published output limit when that is smaller; the rest
is the input capacity. A declared `max_output_tokens` sizes every reply instead.
Compaction uses the
session's selected provider and model and can add latency, usage, and cost.

Compaction fails closed: a required summary that cannot be validated produces a
retryable error instead of silently dropping older context. Retry after restoring
the selected provider/model or correct its declared context limits to match the
actual runtime. Inspect Workbench/Activity or the read-only chat/run context status
for resolved limits, estimates, usage, coverage, and canonical references.

Do not claim original messages, mission results, events, evidence, or checkpoints
were deleted; they remain unchanged. Do not advise deleting history or mutating a
snapshot. If the complete assembled input still cannot fit, use a model with an
adequate real context window or reduce newly selected/requested context deliberately.

## migration-import-export | Upgrade, import, or export recovery

Keywords: migration failed, migrate database, PostgreSQL, SQLite write contention, migrate-to-postgresql, import 2x failed, legacy import, external chroma, export failed, restore bundle, backup data, nebula zip, engagement bundle, bundle export, export progress, cancel export, download bundle, leave out artifact files, export disk space, worker stopped during export

Sources: docs/postgresql-migration.md, docs/MIGRATING-2-TO-3.md, docs/NEBULA3.md#import-and-export, src/nebula/v3/importer.py, src/nebula/v3/exporter.py, src/nebula/v3/engagement_exports.py

Before upgrading, quit the desktop, stop manually started Core processes, and back
up the complete Nebula 3 application-data directory, including the database,
artifacts, and workspaces. Never run two Core processes against the same local data
directory while migrating. Administrators can run `nebula-core migrate` followed by
`nebula-core doctor --json`, using the same `--data-dir PATH` for a copied or
nondefault directory.

For an existing SQLite Core, the host-only `nebula-core migrate-to-postgresql`
command copies to an empty PostgreSQL database and verifies row counts and content
digests before commit. First inspect with `--inspect`, stop every Core using the
source, and back up the complete data directory. Supply the target through
`--target-url-file` or `NEBULA_V3_DATABASE_URL`, and acknowledge the stopped source
with `--confirm-core-stopped`. The command preserves the source and configuration;
only after success, set Core's database URL and restart with the same data
directory. Artifacts, workspaces, credentials, and separate memory/checkpoint/vector
stores stay in their existing locations. See `docs/postgresql-migration.md` for
setup, a private verification receipt, and cutover recovery. Browser Settings and
Butler do not execute the offline copy or accept database credentials.

If migration fails, leave the failed directory unchanged. Restore the pre-upgrade
copy to a different directory and run doctor there. Do not restore only the SQLite
file without its artifacts and workspaces.

Quit Nebula 2 before `nebula-core import-2x PATH`. Imports do not modify the source,
follow symlinks, or import model credentials. External Chroma is skipped unless the
operator explicitly reviews the boundary and adds `--allow-external-knowledge`.
Keep the original Nebula 2 folder until scope, assets, notes, findings, evidence, and
source metadata are verified.

An engagement `.nebula.zip` export is an integrity-manifested portable record, not a
full application-data backup or restore mechanism. It can contain unredacted
evidence, raw execution output, and raw results for selected human-terminal security
tools; it also contains metadata-only terminal records. Do not promise a restore path
that Nebula 3 does not provide.

Export the bundle from Reports (**Export engagement bundle**) or ask Butler. Core
builds it in the background and keeps the export through worker handoffs and
restarts, starting it again on the project's next worker; you can leave the page,
and Reports shows progress, a cancel control, and **Download bundle** with its size
when it is ready. A small bundle downloads by itself, only in the browser that
started the export. A large one downloads when you click Download; Chromium browsers
then stream it to the file you choose. Bundles leave out internal telemetry
(workspace provenance and harness quota observations), model request snapshots and
export records; `excluded_records` in the manifest names what else is missing, such
as Butler preferences saved for every project. They carry chat tool steps, resource
relations, the application-model graph, linked memory and Butler's lessons of the
project. Recorded headers keep their value only when their name is known to carry no
credential; other values and cookies read `[redacted]`. Chat messages, tool records
and stored files keep their text as recorded. Tick **Leave out artifact files** in the confirmation to keep every record but not the stored files, which
makes a large project's bundle much smaller. An export stops before the Core host's
free disk falls below 5 GiB (`NEBULA_EXPORT_FREE_SPACE_FLOOR_BYTES`) and says how
much was free. Each project keeps only its newest finished bundle on the Core host.

## mcp-servers | Add, import, or troubleshoot MCP servers

Keywords: mcp, mcp server, mcpServers, mcp.json, claude_desktop_config.json, cursor, vscode, import mcp, export mcp, mcp json format, probe failed, trust local program, stdio, streamable http, on-demand tools, tool search, tool_catalog, mcp server description

Sources: docs/MCP-SERVERS.md, src/nebula/v3/mcp_import.py:import_mcp_config, src/nebula/v3/mcp.py:McpProbeService, src/nebula/v3/tool_catalog.py:rank_for_request

MCP servers are managed in Settings → Automation → MCP servers. Add one with
Add MCP server, or import the JSON file another client already uses:
`nebula-core mcp import FILE` previews the import and
`nebula-core mcp import FILE --apply` saves it. The file keeps servers under
`"mcpServers"` (Claude Desktop, Claude Code, Cursor), `"servers"` (VS Code
`.vscode/mcp.json`), or `"mcp": {"servers": ...}` (VS Code `settings.json`),
each keyed by name. A local server uses `command`, optional `args`, `env`, and
an absolute `cwd`; a remote server uses an `https://` `url` and optional
`headers`. The legacy SSE transport and VS Code `${input:...}` prompts are not
supported. The full field reference is docs/MCP-SERVERS.md.

Write credentials as `${NAME}` or `${env:NAME}`; Nebula stores a reference to
that environment variable of the Core process. Literal credentials in headers or
credential-named `env` entries move to the operating-system credential vault,
and are reported invalid when the vault is unavailable. An optional `nebula`
object per server sets `default_approval`, `tool_overrides`, `enabled_tools`,
`disabled_tools`, `required`, and timeouts. Re-importing a server with an
existing name updates only what changed in the file and keeps settings made in
Nebula; `--skip-existing` leaves it alone and `--replace` overwrites it.
`nebula-core mcp export FILE` writes the same format without secret values.

New servers start disabled, and local programs start untrusted, unless the
operator ticks Enable after import (CLI `--enable`) and, for local programs,
Trust (CLI `--trust-local-programs`); Tool approval (CLI `--approval`) sets
risk_based, ask, allow, or deny for new servers. Nebula probes servers it
enables on import. A trusted local program whose command, args, env, or cwd
changes on re-import becomes untrusted and disabled unless Trust is ticked
again. To use a server that is still disabled, choose Edit and tick I trust
this local program for a stdio server you trust, then Probe, then Enable. If
Probe fails, read the detail on the server card: a
stdio command must exist on the Nebula host, `${NAME}` variables must be set in
the Core environment, and HTTP endpoints must use HTTPS unless they are on
loopback. Do not suggest enabling a server the operator has not reviewed, and do
not ask the operator to paste secret values into chat.

Tools from unticked MCP servers load on demand. The assistant receives a compact
directory of their names, servers, and short purposes on every routing request,
including after chat compaction. It searches with `tool_catalog.search`, reads a
full schema with `tool_catalog.load`, and runs one through `tool_catalog.call`;
the tool's own approval and scope rules still apply. Ticked MCP servers and
project-pinned tools still send their full schemas with every request. Search
runs locally on the Nebula host using the same embedding model as project
documents, and uses keyword matching until that model is ready. Loading on
demand is on for every project; a client can turn it off per project by setting
`on_demand_tools` to false on the project scope, which sends every tool with
every request again.
Give a server a short description of what it is for (Edit, or `description`
in an imported file): Jev ranks servers by it, and when one of the server's
tools is picked for a turn the assistant is told which server it comes from and
what that description says.

## release-boundary | Requested feature is not in the initial Nebula 3 release

Keywords: feature missing, topology, scanner import, comparison, screenshot, multiple terminals, html notes, command search, remote worker, a2a, third party plugin, restore

Sources: docs/NEBULA3.md#current-release-boundary

The initial Nebula 3 release does not include scanner import, topology, comparison,
full-desktop capture, multiple detached terminals, rich HTML notes, legacy Chroma
command search, or always-on AI suggestions. PostgreSQL team authorization,
OIDC/RBAC, remote workers, A2A, signed third-party plugins, and advanced
specialist environments are separate projects. Engagement bundle restore is also
not currently available. MCP is included: operators add MCP servers in Settings >
Automation > MCP servers and select them per Assistant turn.

State that the requested capability is outside the current release boundary. Do not
invent a hidden setting, endpoint, plugin, screen, compatibility flag, or roadmap
date. Where applicable, offer only an implemented adjacent workflow documented in
another article, such as importing a complete Nebula 2 engagement, using one active
Terminal per Project, uploading knowledge documents, or exporting an
integrity-manifested record.

## host-capacity | Host pressure admission

Keywords: host capacity, CPU load, memory, I/O pressure, Butler, telemetry, waiting for host pressure, turn off a check, 100%

Sources: src/nebula/v3/host_load.py, src/nebula/v3/provider_scheduler.py, src/nebula/v3/harnesses.py, src/nebula/v3/missions.py

Settings → Setup → Host pressure controls new starts for providers, harnesses
and missions. CPU use, memory use (1 minus available ratio), runnable tasks
divided by effective CPU capacity, and Core-cgroup I/O PSI `some avg10` each default to 80%.
Any available reading at or above its saved threshold queues new work. Falling
below every threshold permits admission; there are no lower recovery thresholds.
Running work continues. Unknown metrics do not count as pressure.

A threshold of 100% turns that check off. On a host that other workloads keep
saturated, CPU use reads 100% and runnable tasks exceed the CPU count, so new
chats show "Waiting for host pressure" and never start until those checks are
set to 100%. Keep memory use on unless memory budgets protect the host.

Core I/O PSI is the recent share of time with at least one Core-cgroup task
stalled on I/O; it is not disk utilization. Host load average and host I/O PSI
remain read-only telemetry and do not defer Core starts. Pressure-queued work
holds no provider or background slot.
Provider capacity can still queue work below 80%; its reason is distinct from
host pressure. Defaults are 60 provider slots and 58 background slots, reserving
two for direct chats. Explicit environment overrides remain authoritative.

Butler reads `nebula.work.host_pressure` or `nebula.global.host_pressure` and
uses `nebula.settings.api_request` GET/PUT `/api/v1/host-pressure`. Use fresh
`host_id`, `expected_revision` and `thresholds` with `cpu`, `memory`, `load`, `io`
ratios greater than zero and up to one; 1 turns that check off. Read back saved and effective thresholds,
current readings, waiting metric and effective concurrency. Saves apply live and
persist across restarts. `nebula.work.host_load` remains a current telemetry read.

Settings → Setup → CPU budget saves one policy on the connected Core host,
shared across its projects and browsers. Enable background PDF workers starts
one Core-owned pool for saved-report PDF generation on Linux. Automatic uses
roughly half the available CPUs, with a minimum of one and maximum of four;
Custom selects whole worker CPUs within those bounds. Core verifies each owned
worker's Linux CPU affinity and reports its live count. This pool does not limit
chat runtimes, arbitrary external tools, LLMs or GPUs.

Butler reads `nebula.work.host_cpu_budget` or scheduled
`nebula.global.host_cpu_budget`, then uses Settings GET/PUT
`/api/v1/host-cpu-budget` with fresh `host_id`, `expected_revision`, `cpu_limit`
(`null` for Automatic) and `enabled`. Include `enabled=true` or `enabled=false`
only for an explicit activation or disable request; omitting it preserves the
current enabled state. Existing policies migrate to disabled. Read back the
saved revision, `executor_state`, `worker_count` and `apply_state`. A saved enable
request can still be starting, draining or failed. Report running only after
`executor_state=running` and `apply_state=applied`; disabled requires
`executor_state=disabled` and zero owned workers. Poll fresh Core reads while a
transition is pending. Unavailable worker counts remain unknown, never zero.
Lower limits repin the old workers before draining;
accepted jobs finish before the old pool exits and a replacement starts.
Disabling drains accepted work and stops the processes, then restores standard
PDF generation. Startup failure is retryable by saving again; disabling permits
standard export. Unsupported hosts explain why activation is unavailable.
Reload before retrying a revision or host conflict. Externally injected quota
executors expose their budget but cannot be started or stopped by this control.
