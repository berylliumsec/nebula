# Automation runtime

Nebula gives agents a general Bash runtime instead of installing or assigning
catalogued tools. The model-visible contract is fixed:

- `run_command` executes a complete command with
  `/bin/bash --noprofile --norc -c`.
- `process_io` polls, writes to, or terminates a process.

Each project's policy chooses where those commands run: **Host** or
**Docker**. New projects start in Host mode; a project without a saved policy
keeps the older Docker fallback. Change it under **Project policy and network
scope**.

## Host mode

`run_command` runs Bash directly on the Nebula host as Core's OS user. The
default working directory is the linked project folder; absolute paths, other
host folders, and mounted devices are reachable subject to OS permissions. Host
OS networking applies to every command (`network` is `host`), so container VPN
and egress isolation do not. The operator must acknowledge Host access for the
project before its first command.

On Linux, Host commands run through the protected local memory runner
(`nebula.memory-runner/v1`), and they wait in one Core-wide queue when Host
capacity is full (**Settings → Host commands**). Without a running runner, and
on macOS, Host commands are held. See [Memory budgets](MEMORY_BUDGETS.md).

## Docker mode: Kali image and session boundary

`rg`, Python, Git, curl, shell utilities, and security programs are normal
executables on `PATH`. Their exact paths and package versions are generated from
the prepared image, included in the bounded agent capability description, and
shown under **Settings → Automation runtime**. The derivative explicitly includes
`bash`, Python 3, `rg`, Git, and curl in addition to Kali's headless security set.

Docker mode uses the existing Kali headless image prepared by Nebula for the
human terminal. Preparation resolves the official Kali base, builds the verified
local derivative containing Nebula's egress helper, generates a binary inventory,
and freezes the local image ID and runner revision. Agent sessions always start
with pulling disabled.

The first build downloads the full Kali tool set and can take many minutes. If
Core stops during a build, prepare the runtime again; the unfinished image is
not kept. The runtime is reported ready only while the prepared image is still in
container storage. If the image was removed, preparing again rebuilds it. When
Core itself runs in a container, keep its container storage on a persistent
volume so replacing the Core container does not discard the image. With rootless
Podman inside that container, also mount `XDG_RUNTIME_DIR` as tmpfs. Podman keeps
a process ID there that must not survive a restart; if it does, every Podman
command fails with `cannot set user namespace` until `libpod/tmp/pause.pid` in
that directory is deleted. Container commands also need delegated memory limits;
see [Rootless Podman](MEMORY_BUDGETS.md#rootless-podman).

A first build often takes several minutes. Core allows 90 minutes for preparation
and 20 minutes for a web search download; other host requests keep a 150-second
limit. A build that is stopped also ends its container step.

Each chat, mission, or harness session receives one container. Only its Project
workspace is mounted. The root filesystem is read-only; `/tmp` is isolated; the
worker is non-root; capabilities are dropped; no host credentials, sockets, or
control data are inherited. Files and background processes persist until session
teardown, while `cd`, aliases, and exported shell variables do not persist across
commands. Full-screen PTY programs are not supported by the agent runtime.

Core launches the container engine and every `exec` operation with argv-based
subprocess calls. User command text is an argument to Bash inside the container
and is never interpreted by a host shell. Each command runs in its own process
group so timeout, cancellation, and session cleanup terminate descendants.

## Approval policy

Projects choose one execution policy. New projects start with `never`.

- `always` requires approval for every new command.
- `on_boundary` runs workspace-only commands automatically and prompts once when
  the session first requests `network=project_scope`. Host-mode commands never
  request it, so they run without that prompt.
- `never` runs commands automatically and activates configured Project scope when
  explicitly requested.

Approval cannot override a disabled runner, missing runtime, expired scope, or a
filesystem/network sandbox denial.

## Project-scoped autonomous browser control

Operator-directed browser tasks may opt into the existing Mission/AgentRun lifecycle
with a `browser_autonomy` request. Core creates a durable lease pinned to one
BrowserSession, identity, target subset, Project scope revision, allowed risk
classes, credential references, and command/request/body budgets. Browser and
proxy capabilities are fixed declarative tools (`browser.observe`, `navigate`,
`control`, `interact`, `extract`, `replay`, `capture_evidence`, plus bounded
`proxy.*` operations); arbitrary JavaScript, cookie/storage/password/token
reads, raw secret arguments, and scope expansion are not tools.

The approved duration covers the run, not the wait before it. The lease of a
queued or scheduled Mission grants nothing until the Mission starts; Core then
checks the Project scope and the approved grants again and starts the duration
once. If the lease was revoked, the Project scope changed, or another run
controls the session, the Mission fails without running. A recovered Mission
keeps its first expiry and budgets. Core revokes the lease when the run ends,
and each occurrence of a recurring Mission gets its own lease with the same
approved limits.

Commands are durable and idempotent. A paired desktop-only worker claims them,
executes them through the visible native webview and session proxy, and submits a
bounded redacted receipt. The worker is mounted at the desktop application shell,
so leaving the Browser page does not stop an active run. Mobile clients can
observe state and invoke emergency stop but cannot claim native commands. Lease
expiry, scope revision changes, command expiry, budget exhaustion, run stop, and
native/upstream failures fail closed and disable run-owned rules. Credential use
accepts only an authorized `credential_ref`; native code resolves it ephemerally
for bounded fill actions and never returns the secret.

The browser proxy supports Project CA lifecycle, scope compilation, redacted
metadata/header capture, explicit 1 MiB text/JSON/form/XML body artifacts,
HTTP/2, WebSocket frames, declarative bounded mutation, and secure authenticated
HTTP/HTTPS CONNECT or SOCKS5 chaining. Binary, compressed, malformed, and
oversized body captures remain metadata-only or fail closed; upstream URLs
cannot contain userinfo and upstream credentials remain protected references.

## Project-scoped networking (Docker mode)

Docker sessions start offline. A command can request `project_scope`; it cannot supply a
target address, hostname, or port. Core freezes the Project policy and installs
its complete CIDR, domain, wildcard-domain, and TCP-port boundary in the session's
network namespace.

The namespace has a policy DNS resolver. It refuses unapproved names, validates
exact and wildcard boundaries, follows only the approved query's CNAME chain,
and opens TCP rules only for validated response addresses. Private, loopback,
link-local, reserved, and rebinding answers fail closed unless the destination is
explicitly authorized by CIDR. Worker DNS to any other resolver is blocked. URL
path entries cannot constrain arbitrary shell networking and do not authorize a
session by themselves. When a frozen scope expires, Nebula destroys the session
and its background processes.

## Receipts and artifacts

Every command records the command hash, working directory, runtime digest,
runner and policy revisions, effective network grant, timestamps, status, exit
code, cancellation/timeout state, and output sizes. Complete retained stdout and
stderr are immutable artifacts. Models receive redacted bounded results and use
artifact search/read capabilities for focused retrieval. Command execution does
not scan the workspace to infer file changes.

Use `nebula-core runtime status` to inspect readiness and
`nebula-core runtime prepare` to prepare or re-verify the Kali runtime. The main
`nebula-core doctor --json` output includes runtime diagnostics.
