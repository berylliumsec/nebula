# Headless Core and paired terminal Assistant

Run Nebula Core on a server and use Assistant or Butler from a terminal. Neither path
opens a desktop or browser, and neither requires a frontend build. Core retains
projects, model configuration, Butler conversations and running work. The client
holds only a revocable paired-device credential.

## Lightweight client installation

The separate `nebula-client` package supports Python 3.11–3.13 on Linux and macOS.
Install the wheel from the matching Nebula release in its own environment:

```console
pipx install /path/to/nebula_client-VERSION-py3-none-any.whl
```

The client requires only HTTP and terminal packages. It does not install Core,
model libraries, browsers, databases, Node or Rust. Configure models and tools on
Core first. For a source build, run `python -m scripts.build_terminal_client`;
the independent client build produces a wheel, source distribution and checksums.

Pair as described below, then run `nebula-chat` or
`nebula-chat shell --project "My project" --chat "My conversation"`.
`nebula-core chat shell` exposes the same shell on a full installation.

## Interactive Assistant

The shell checks Core terminal protocol 1. On an interactive TTY it opens a
full-screen view with a project/chat rail, transcript, live activity, and
composer. F2 browses projects, F3 browses conversations, F4 opens a searchable
command menu, F5 shows detailed activity, F8 opens pending approvals, and F11
opens the selected project's Snapshot. To see
selectable slash commands in nebula-chat, type `/` at the start of the composer.
The command list follows the current conversation. Keep typing to filter it,
use Up/Down and Enter to run a selection,
or Tab to insert it without running. Scroll the transcript with the mouse wheel
or trackpad, or press Page Up/Page Down from the composer to read earlier output.
Ctrl-Home jumps to the first loaded line; Ctrl-End returns to the latest output
and resumes automatic following. New output does not move you away from earlier
messages while you are reading. Tab switches between the transcript and composer
without losing your draft. In the composer, Up recalls the most recent message
you sent in this conversation; keep pressing Up for older messages, or Down to
return to your unsent draft. Up still moves within a multiline draft until its
first line, and editing a recalled message starts a new draft. Recall uses the
already loaded chat history and does not request another Core read. Ctrl-C clears
unsent text. Press it again within four seconds to stop a supported selected
turn; typing or submitting a new draft resets the sequence. While an earlier
command or send finishes, Enter keeps what you typed as the next input, and
Ctrl-C returns it to the composer above anything typed since. A draft kept while
a function key's command runs comes back above text typed meanwhile; if you are
typing a command, the draft returns after it. A message Core rejects after the
composer has opened again returns the same way; plain mode prints it. In a
full-screen menu, Ctrl-C closes the menu.
The view updates as Core accepts, queues, and works on a turn, before the first
answer text arrives. A Core whose project worker is still starting may save a
message or change before running it; the client then shows **Saved in Core;
waiting for its execution owner**, keeps the message out of the draft, and follows
the saved request for up to two minutes. If it has not started by then, nothing is
resent: `/follow` attaches when it starts and `/status` reads its state. A saved
change such as a rename is read back the same way before it is reported. Progress and requests for action stay visible during input.
The activity strip and header animate while connecting, opening a project or
conversation, reading a catalog page, sending a turn, reconnecting, or following
active Core work. They show the current step and local elapsed time where known;
they stop when the operation ends. `NEBULA_CHAT_REDUCED_MOTION=1` keeps the same
labels and feedback with a stationary indicator.

### Screen layout and copying

The transcript, activity strip, and composer fill the available terminal pane
beside the conversation rail.
The transcript gives You, Assistant, and status notes separate visual markers
and keeps long messages at a readable line length. Exact repeated long user
requests are summarized after their first appearance. F10 Source shows every
original message and its Markdown text; F10 Render returns to the reading view.
F12 Copy temporarily disables mouse reporting so you can drag across the chat
screen and use the terminal's native copy shortcut. F12 Scroll restores wheel
and trackpad scrolling; keyboard scrolling works in either mode. Menus keep mouse
controls. F10 Source exposes the exact message text for copying.
At narrow widths the rail hides, leaving the transcript and composer usable.
If macOS Terminal has a split pane open, press Shift-Command-D to close it and
give the Assistant the full window height.

### Conversation status in the rail

The rail labels the selected chat **Running**, **Waiting for action**, **Idle**,
or **State unknown** using Core's turn state. Waiting calls for `/status` to
inspect the next action; unknown is never treated as idle. Only the selected
chat refreshes every five seconds. F3 reads fresh states for the project's
other chats when you browse them; reopen F3 to refresh that list. A queued
turn and a pending action remain visible without an animated progress
indicator. Other chats' action notices stay out of the current transcript;
F3 marks those waiting for action. At narrow terminal widths, F3 shows
compact RUN/WAIT/IDLE labels.

### Project Snapshot

Open `/snapshot` or press F11 for the selected project's Core-owned summary:
latest Work check-in, asset and finding totals, the latest mission's status,
progress and model cost, and pending approvals. The full-screen panel scrolls;
press R to refresh it and Escape to return to the same chat. It reads project
data only on open or refresh. The plain terminal prints the same summary when
`/snapshot` runs. `/status` remains the selected conversation's turn state, and
`/results` remains published results rather than this dashboard summary.

### Work board

Open `/board` or choose it from F4 Commands to view the selected project's Work
board without leaving chat. Tasks are grouped into Backlog, Ready, In Progress,
Blocked, Review and Done. Up/Down selects a task; Enter or Tab focuses its
scrollable description and latest 200 check-ins, including blockers and next
steps. Tab cycles through details, Search and the task list; `/` focuses Search.
Search matches titles and descriptions. R (or Ctrl-R while searching) refreshes
from Core and retains the selected task when it still matches. Escape returns
to the same chat and unsent draft; running chat work continues. It is an
on-demand view, not a live activity feed. The board also takes the web Work
page's actions, each read back from Core: N creates a Ready item (title and
optional description); U checks in on the selected item (summary, optional next
step and blocker, and its status, defaulting to the current one); T tracks the
current conversation as a new In Progress item linked to it, offering the
conversation's current title from Core (including the name Core gives a new
chat after its first turn) as the default; L links the
selected item to the current conversation (refused when another conversation
owns it); A turns agent Work tools on or off. Prompts open inside the board;
Enter saves and Escape cancels without a write. The status line reports Core's
result, including when Core's status differs from the one chosen (a check-in
with a blocker is saved as Blocked). "Not saved" means Core refused the write or
never received it. When the reply was lost, the line says the write is
unconfirmed and the board reloads: check it before repeating. Repeating the same
new item, check-in or tracked conversation from this terminal session adds no
duplicate. Tracking a conversation whose earlier item
is Done creates a new In Progress item, as the web page does. Work has no delete or title edit here or in the web page. The
plain terminal prints tasks grouped by status when `/board` runs; run it again to
refresh, and use `/board new`, `/board update`, `/board track`, `/board link` or
`/board tools` for the same actions.

### Project Notes

Open `/notes` to browse the selected project's saved Notes without leaving the
chat. The full-screen panel loads notes on open and refresh only. Up/Down selects
a note, Tab moves between the list, title and Markdown body, and Ctrl-N starts a
new note. Ctrl-S saves to Core and shows the saved revision. Ctrl-R refreshes;
M loads more notes when available. From the list, D checks report dependencies
before offering deletion. Escape returns to chat; unsaved text requires an
explicit save or discard. A revision conflict keeps the draft visible for
copying; press Ctrl-R twice to discard it and reload Core's version. Chat work
continues while Notes is open. Notes editing requires an interactive full-screen
terminal.

### Answer timing and thinking

Each answer heading shows the turn's elapsed time and token usage from Core, for
example `ASSISTANT · 8.2s · 1,234 tokens`; a stopped answer shows `Stopped`.
The model's thinking stays collapsed to one `Thinking · N words` line while it
streams and in saved history. `/thinking` shows the full thinking above each
answer and reads saved thinking from Core on demand for the latest 20 answers;
run it again to collapse it.

### Edit, retry and search messages

`/chat edit` puts a sent message back in the composer without changing Core.
Enter rewinds the conversation to that message and sends the edited text, keeping
any images it carried; Ctrl-C cancels the edit. `/chat bulk` selects several
conversations (or all of them) and archives, restores, pins, unpins, flags,
clears flags or deletes them; deletion requires typing the count, and every
result is verified against Core. `/chat finish` asks the model to write the
missing final answer of a provider turn that stopped without one; in a harness
conversation, `/chat retry` starts a linked retry of a failed or stopped turn.

`/search` finds saved messages in this conversation; its menu widens the search
to every conversation in the project or limits it to bookmarked messages, and
choosing a match opens that conversation at the match. `/bookmark` bookmarks a
saved message or removes its bookmark. `/side` opens a side chat: a temporary
branch with the conversation's history, for a quick aside without tools, MCP or
attachments. Its menu lists the conversation's side chats, starts a new one,
returns to the main chat, or closes and discards the current side chat. F3 and
`/chats` mark pinned, flagged and archived conversations, list pinned ones first
and archived ones last, and search every conversation in the project.

### Follow-up queue, model and MCP choices

`/queue` lists the conversation's follow-ups in the order Core will send them,
numbered, with the queue's paused state. Its menu adds a follow-up (sent after the
running turn, or held for later when idle), edits one, moves one up, down, first
or last, removes one, retries a reviewed one as new, pauses, resumes or clears the
queue, and while a turn runs, **Send one now** stops that turn so the chosen
follow-up goes next. `/now message` does the same for new text: it stops the
running turn and sends the message first, as the GUI's Stop and send does.
`/model` in a saved conversation switches provider models through Core's checked
runtime switch, also when the conversation was on a harness; a model not yet
verified for tool use is verified first, and a switch Core defers says it applies
after the running work. `/model` also lists **More <provider> models · adds to
allowed**: models the provider reports beyond its allowlist. Choosing one adds it to
the provider's allowed models in Core, read back, and then switches to it, as the
GUI's model picker does. Model, effort, MCP, hook and subagent choices also become
the project's defaults for new chats, as they do in the GUI, and a new chat starts
with them. `/mcp` shows each server as always loaded, on demand, excluded next
turn or not sent; its first row chooses whether selected tool schemas are always
loaded, and `/mcp exclude` keeps on-demand servers out of the next turn. When a
turn would share tool or context results with a cloud runtime that permits it,
the prompt offers **Always allow for** that runtime, saved on the runtime in Core
until it is turned off in Settings. For a new harness chat, `/settings` offers
**Resume a harness session** to continue a saved or external harness session.
`/attachments` can remove every pending attachment at once.

### Goals, approvals and subagents

`/goal complete` asks for a completion summary and at least one evidence item
(one per prompt; a blank entry finishes) and records each as operator
confirmation, which Core requires before a goal can complete. A goal action that
meets a newer revision retries once on fresh state. `/goal child` starts a child
goal while the goal runs and can open its conversation; `/goal children` lists
child goals and opens one. `/approvals` (F8) also lists subagents' pending
requests, decided with Allow once or Deny. For the conversation's own request it
offers Approve, Reject, Stop, **Edit the request, then approve** (provider turns;
the exact JSON arguments are edited in place) and, for an SSH command, **Always
allow on** that host, which saves the host's approval setting before approving.
`/agents` lists the conversation's subagents with status and elapsed time; choose
one to read its result, open its conversation to read or message it, or stop it,
or stop all running subagents at once. Subagent and child-goal conversations open
like any other chat.

### Projects and execution policy

F2 and `/projects` list active projects only, as the GUI's project switcher does;
**Archived projects** restores an archived project or deletes it permanently after
a confirmation (a linked folder on the Core host is kept). **Create project** asks
for a name, an optional client name, an optional folder chosen with Core's host
folder browser, and Host or Docker mode. `/project` shows the selected project's
folder, status and execution mode, and renames it, relinks its folder, edits its
execution mode and command policy (approval, network, maximum command time), edits
its network scope (authorization, allowed domains, CIDRs, ports and URLs, active
window, prohibited actions, concurrency, local-only, tool suggestions, web search
and always-loaded tools), or archives it. URLs are entered one per line, because a
URL may contain commas. A date or a time without a time zone is taken in the
terminal's own zone, and a date means 00:00 that day. Host mode, all destinations and bypassing
Nebula permissions each ask for confirmation, and every change is read back from
Core. A remembered archived project is not reopened at startup.

The execution policy menu also sets the project's **VPN route** in Docker mode:
direct, scope-filtered egress or a saved OpenVPN profile whose credentials are
available. Choosing a VPN turns network access on, as the GUI's "Use for this
project" does, and turning network access off clears the route; Host mode does
not use container VPN routes. Upload or remove VPN profiles in Settings ›
Automation runtime. `/project followup` edits **Tool follow-up** (the after-tool
assistant): suggest next steps, take notes, and the analysis runtime and model
from enabled providers' allowed models or harness models. A cloud runtime must
permit sensitive data and needs an explicit confirmation that redacted tool
output may be sent to it. Each change saves the whole setting with the project's
revision and is read back from Core.

### Typing ahead and multi-select menus

If you press Enter while a command or send is still finishing, the entry is kept
as the next input instead of being dropped: the footer shows **Next:** with the
text, it runs as soon as the shell is ready, and Ctrl-C puts it back in the
composer for editing. In multi-select menus, Space toggles the highlighted row
until you start typing a search; after that Space is part of the search, so
multi-word searches such as `Select all` work. Enter always toggles. A prompt
that opens with a suggested answer puts the cursor at its end, so typing adds to it.

### Catch up, evidence and tool results

Opening a conversation summarizes what changed since this terminal last read it:
new answers, results, failed responses and actions waiting for you. `/catchup` lists them; choosing one opens the answer or the failed
response's details, and `/catchup read` marks the conversation read on this device.
Answers you watch arrive in an open conversation count as read, as at the bottom
of the GUI's transcript; while a catch-up summary waits, they join it instead.
`/quote` adds a saved message to your draft as a `> ` quote (an answer without its
progress notes). `/evidence` shows an answer's supporting evidence: retrieved
sources, observed tool results, artifacts and stated limitations. `/turn` shows a
response's status, model, timing and error, and opens its source message.
`/results` lists the conversation's retained results. Choosing a tool result
opens its output, as the GUI's artifact inspector does: read it in pages (continuing
inside very long lines), search every output of that tool call with more matches on
request, or save the raw output to a file on this client after confirming it may be
sensitive. For a harness conversation, `/activity` also offers **Stop subagent** for
the harness's own running subagent tasks when the harness advertises subagent
control, and **Rewind files** to a checkpoint while idle when it advertises
checkpoint rewind.

### Menus and slash commands

Searchable menus include **New conversation** and **Butler**. The client remembers
the last selected project/chat separately for each paired Core and validates
them when reconnecting. Names, models and skills come from Core catalogs.
Use arrow keys and search in the full-screen menus. With `NEBULA_CHAT_PLAIN=1`
or redirected input, use numbered menus, `/next` and `/back` to browse pages;
`more` loads another catalog page.

| Command | Workflow |
| --- | --- |
| `/core`, `/projects`, `/chats`, `/new`, `/butler` | Switch paired Cores, select, create or restore a project, resume a main agent chat, or open Butler |
| `/project` | Rename, relink, set execution mode, command policy, VPN route, network scope and tool follow-up, or archive the selected project |
| `/chat` | Rename, pin, flag, archive, restore, branch, rewind, edit and resend, retry, finish an unfinished answer, export visible text, delete, or act on several conversations (`/chat bulk`) |
| `/search`, `/bookmark` | Search saved messages in this conversation or project, optionally bookmarked only, and open a match; bookmark a message |
| `/side` | Open, start, leave or close a side chat of the current conversation |
| `/thinking` | Show or collapse the model's thinking in the transcript |
| `/history`, `/history more`, `/context`, `/activity`, `/results`, `/snapshot` | Read saved history, context usage, activity, retained results and the selected project's Snapshot |
| `/notes` | Browse, create, edit, refresh and delete the selected project's saved Notes in the full-screen TUI |
| `/board` | Browse the project's Work board, create items, check in, track or link the current conversation and toggle agent Work tools, each read back from Core |
| `/model`, `/settings`, `/mcp` | Select Core models and supported next-turn controls; `/mcp` selects this conversation's probed MCP servers |
| `/skills`, `$name` | Toggle several skills for the next turn in one picker; `$name message` selects one skill for that message |
| `/goal` | Create, inspect, edit, start, pause, resume, cancel or complete (with evidence) a Core goal, including budgets, retained skills and child goals |
| `/agents` | Open main or subagent conversations, read a subagent's result, stop one subagent or all |
| `/approvals`, `/input` | Approve, edit, reject or stop an exact action (including subagents' and SSH always-allow) or answer a pending question; secret answers use hidden input |
| `/queue`, `/now`, `/schedule` | Add, edit, move, send now, remove, pause, resume or clear Core follow-ups; stop the running turn and send a message next; manage provider-chat schedules |
| `/attach`, `/attachments` | Upload a client document/image, browse Core files/knowledge, preview exact excerpts, or remove pending attachments |
| `/status`, `/follow`, `/detach`, `/steer`, `/stop`, `/quit` | Read state, attach/detach output, guide a supported active harness, stop a selected turn, or exit |

### Sending, skills and settings

Enter sends; Escape followed by Enter inserts a newline, also in the goal's
completion criteria and plan steps (one per line). Pasted multiline text
requires a separate send. While a turn is active, ordinary text queues a durable
follow-up; `/steer` explicitly guides a supported running harness. In the
full-screen view, the first Ctrl-C clears the draft and a second press within
four seconds stops a supported selected response. In plain mode, Ctrl-C at the
main prompt stops it immediately. Ctrl-D or `/quit` detaches and
leaves Core work running. Switching conversations also detaches the viewer.

Normal skills apply once. `/skills` can attach up to eight Core-managed project
skills and one installed harness skill. Installed harness skills use a single
native invocation per turn; choosing another replaces the earlier one. The
full-screen picker shows selected names and checkmarks; Space or Enter toggles,
Ctrl-S saves, and Ctrl-G cancels without changing the draft. `/goal skills`
uses the same picker for up to 20 retained Core skill snapshots. Goal skills
retain Core's immutable snapshots. Assistant settings apply on the next turn;
changes from another device are reread before sending. A revision conflict asks
for fresh review instead of overwriting another device's choice.

`/mcp` and **MCP servers** in `/settings` show enabled, probed servers visible
to the selected project. Check several and save once. The count in the chat
header reflects Core's saved configuration. Unprobed or disabled servers need
attention in Core before they can be added to a conversation.

The `/settings` menu stays open after each change and rereads Core before the
next choice. Select **Done · return to chat** or press Ctrl-G to leave it.

### Attachments and local files

Local attachment/export paths refer to the client. Workspace and skill paths
refer to Core. Documents are uploaded to the project's Core knowledge library;
preview the exact bounded excerpt before attaching it. Image bytes are validated
by Core and require an image-capable runtime. Pending attachments and unsent drafts
stay in client memory; uploaded sources remain on Core after removing a draft
attachment. No provider keys or transcript mirror are stored on the client.

### Reconnecting and uncertain requests

Output follows Core sequence/epoch cursors. Network recovery attaches only to
known existing turns; an uncertain submission is never automatically resent.
If a goal action times out, it may already have completed in Core. Use
`/goal show` to read its saved state before deciding whether to retry.
If Core could not be reached at all, the message was not sent; it stays in the
draft and can be sent again. If the connection was lost after sending, sending
again first asks Core about that exact submission. A saved message is not sent
twice, and one Core never received is sent with its original identity. A Core
that cannot answer asks you to confirm instead.
Use `/status`, `/history` and `/follow` to recover, or `/chats` to locate a newly
saved conversation whose acceptance response was lost. Core retains its existing
permissions, scope and data-sharing consent. Browser-owned actions, Voice,
editors, notebooks and embedded terminals still use their existing interfaces.
For cloud tools, a provider or harness profile's standing tool-result consent
avoids a confirmation on every message; otherwise the client asks for that
turn. Project knowledge consent follows the saved chat setting separately.

### Plain terminals

`NO_COLOR`, terminal resizing and plain numbered menus are supported. Set
`NEBULA_CHAT_PLAIN=1` for a scrolling prompt. Ctrl-G or Ctrl-C closes a full-screen
menu; `/cancel` or Ctrl-C closes a plain menu. Prompts that take one entry per
line, such as a goal's completion criteria, read lines until a blank one.
Noninteractive prompt execution is
deferred.

## Start headless Core

From a source checkout, install Python dependencies with `poetry install --only
main`. Node, Rust, a display server and downloaded browser binaries are not needed
for terminal text chat. Browser automation and container tools have their own
runtime requirements when used.

```console
poetry run nebula-core headless --host 0.0.0.0 --port 8765 --allow-remote \
  --tls-cert /path/to/core-cert.pem --tls-key /path/to/core-key.pem \
  --data-dir /path/to/nebula-data
```

Use a certificate valid for the Core hostname and trusted by the client. A
private CA works with the client's `pair --ca-cert /path/to/ca.pem` option; the
client remembers this path and continues to verify TLS. Keep the private key on
the Core host. The listener must also accept loopback connections so the host can
issue pairing invitations. `0.0.0.0` provides this for IPv4. Restrict access to
your intended network.

After startup, authenticated `GET /api/v1/host-pressure` reports effective
`concurrency.provider_limit` and `concurrency.background_limit` (60 and 58 by
default; `NEBULA_PROVIDER_CONCURRENCY` and `NEBULA_BACKGROUND_CONCURRENCY`
override them, up to 64), along with live readings and saved/effective pressure
thresholds. Verify this response rather than assuming a launcher passed its
intended values.

A project's execution worker stays for 5 minutes after the project's last
request (rename, archive, a chat message) even when the project has no open chat,
so the next action does not wait for a new worker to start. Set
`NEBULA_IDLE_WORKER_GRACE_SECONDS` (0–3600; 0 retires idle workers at once) to
change it. The grace ends early while another project is waiting for a worker
that Core could not place.

An open project in the GUI also keeps its worker. While a project page is
visible it holds a view lease (renewed about every 30 seconds, lapsing after 90),
and Core starts the project's worker for it, so Notes, Findings and Evidence load
even when the project has no open chat. Reading a project never starts a worker
by itself. The idle grace starts when the page leaves the project or its lease
lapses. A view lease never overrides the memory budget: while Core cannot place
the worker, the page shows "Waiting to start this project" with Core's reason.
Clients hold a lease with `PUT /api/v1/engagements/{project}/view-leases/{lease_id}`
(optional `ttl_seconds`, 30–300) and end it with `DELETE` on the same path.
The terminal Assistant (`nebula-chat`) holds the same lease while it shows a
project, in a saved conversation, a new conversation or Butler: it asks for 90
seconds, renews about every 30, retries a failed renewal after 10 seconds (so a
Core restart or reconnect renews or recreates the same lease), moves the lease
when you open another project, and releases it when you switch Core or quit.

Core prints its host administration token once at startup. Keep it on the host;
remote chat uses device pairing. `NEBULA_V3_API_TOKEN` can supply the host token
for both startup and invitations. Headless mode keeps authentication enabled and
requires TLS plus `--allow-remote` for a remote binding. A loopback-only API can
also run as `nebula-core headless`; paired chat still needs an HTTPS listener.
The existing `serve` administration command remains available.

Use a dedicated data directory for a new server. To use existing saved projects
and providers, shut down their previous Core before opening that same directory.
Only one Core process may own a SQLite data directory.

## Pair entirely from the terminal

On the Core host, use its loopback origin and enter the host token at the hidden
prompt. Its TLS certificate must cover the loopback hostname or address too.

```console
poetry run nebula-core chat --core https://127.0.0.1:8765 invite \
  --ca-cert /path/to/ca.pem
```

The command displays a single-use pairing secret and six-digit confirmation
code. They expire after five minutes. On the client:

```console
poetry run nebula-chat --core https://nebula.example:8765 pair \
  --ca-cert /path/to/ca.pem
poetry run nebula-chat projects
poetry run nebula-chat chat --project "My project"
```

Omit `--ca-cert` when the system already trusts Core's certificate. Enter the
secret and code at the hidden prompts; they are not command arguments or saved
in shell history. A mistyped code can be retried with the same invitation within
Core's attempt and expiry limits. The CLI confirms the saved device with Core
before reporting pairing success.

`nebula-core chat` exposes the same subcommands as `nebula-chat`, including on an
installation that provides the Core executable. With a source checkout, the
client can also run as `python -m nebula.chat_cli`.

The client remembers the last paired Core. `--core` or `NEBULA_CORE_URL` selects a
different origin, which needs its own pairing. Saved cookies live in
`$XDG_CONFIG_HOME/nebula/chat.json`, or `~/.config/nebula/chat.json`, with file mode
0600. `--config` or `NEBULA_CHAT_CONFIG` chooses another file. No provider keys or
transcripts are saved there. Redirects never forward credentials to another
origin. If a certificate changes, update the trusted CA at its saved path before
reconnecting.

## Legacy Butler chat

`projects` lists names and IDs. `projects --create "My project"` creates a new
project and verifies Core's saved record. `chat` offers a numbered project menu;
`chat --project "My project"` selects by name. Duplicate names require a choice.

The CLI resumes the selected project's current Butler conversation, including
one started in the desktop. It reads that conversation's saved model and
assistant settings before each new message. For a project's first Butler chat,
it offers configured provider and harness models and honors the project's saved
runtime default. Configure a provider or harness on Core first; local provider
endpoints and `env:NAME` credential references refer to the Core host. Existing
provider and project REST APIs remain available for headless administration.

Messages stream in the terminal and remain in Core's transcript. Recent history
appears when reconnecting. When a project's Core worker is still starting, Core
may save a message before running it; the CLI then prints **Saved in Core;
waiting for its execution owner** and streams the answer when it starts. If it
has not started within two minutes, nothing is resent: `/status` and `/follow`
show it when it runs. Use these commands inside chat:

| Command | Effect |
| --- | --- |
| `/history` | Read the latest saved messages from Core |
| `/status` | Read the current turn's status |
| `/follow` | Attach to existing output without starting another turn |
| `/stop` | Cancel the current turn through Core |
| `/quit` or Ctrl-D | Exit the client; Core work continues |

In the full-screen view, press Ctrl-C twice within four seconds to request
cancellation of that exact turn if Core has confirmed its identity; in plain
mode, one press requests it. If the connection ends before confirmation, read
`/status` before stopping or sending again. The client never automatically
resends an uncertain message. A pending turn blocks another submission until it
finishes or is stopped. Approval and input pauses remain visible; browser-owned
actions such as file pickers, downloads and Voice still require their existing
device interface and cannot be completed in this text client.

The terminal tells Core it is a terminal client. Butler then avoids offering
actions that only a web browser can finish, such as opening a page, choosing or
downloading a file, changing the device theme, pairing a device, or confirming a
browser-owned change or deletion. If it tries one anyway, Core refuses it,
nothing changes, and Butler tells you to finish it in the Nebula web app.
Changes Butler saves in Core still work from the terminal.

A Core older than this terminal does not know that it is a terminal client and
refuses the turn before saving anything. The terminal then sends the same turn
once more without saying so, and keeps doing that for that Core until the
terminal restarts. Butler on that Core may still offer browser-only actions;
when one returns a browser handoff, the terminal says it needs the Nebula web
app and that nothing changed, instead of reporting the tool as finished.
Upgrade Core to get the terminal-aware Butler.

Run `nebula-chat unpair` to revoke this terminal and remove its local credentials.
Devices can also be revoked through Core's existing paired-device controls. If
Core already rejected an expired or revoked pairing, `unpair` removes the stale
local entry; then issue a fresh invitation and pair again. A network failure
leaves the credentials available so revocation can be retried.

Unencrypted test networks require both Core's existing explicit insecure-pairing
option and `pair --allow-http`. The headless command requires HTTPS for
remote clients and does not enable insecure pairing.

The Assistant shell supports protocol 1 Core health and the supervisor API v1
health envelope. A supervisor reports API readiness separately; if it is not
ready, wait for Core recovery and reconnect. An explicit incompatible shell
protocol is rejected. Endpoint errors remain visible when a Core feature is unavailable.

On startup, remembered chats are resolved within their saved project. If a chat
was removed, the shell offers selection again; choosing another chat or New
conversation replaces the stale device-local selection without sending a message.

The client assigns a fresh `Idempotency-Key` header to each mutation, including
streamed submissions, so supervisor Core can record its identity. This does not
automatically retry requests. Read saved state after an uncertain result before
submitting another action. Read-only stream reattachment does not resubmit work.
