# Work: operator and agent contract

Work is a project-management surface. Agent tools are on for new projects and
can be turned off per project. A saved off choice stays off. The operator can
keep and read Work records after turning agent access off. Work records stay in
the local Core database.

| Journey step | Observable invariant | State authority | Test layer |
| --- | --- | --- | --- |
| Find Work | Work appears in navigation and lists projects | UI route and Core projects | component and browser |
| Agent access | A new project exposes Work MCP tools; a project turned off does not | Core `Engagement.work_enabled` | API and gateway |
| Linked project access | A parent agent can find and check in to a directly linked child project's Work; unrelated and disabled projects stay inaccessible | Core project hierarchy and Work item ownership | provider and gateway |
| Create item | A saved item appears in its project board | Core `WorkItem` | API and real Core browser |
| Check in | An update appears in history and changes item status. Core saves a check-in with a blocker as Blocked, and the form shows Blocked while a blocker is entered | Core `WorkUpdate` and `WorkItem` | service, API, component, real Core browser |
| Track agent | A live assigned conversation appears as working; a blocked task stays distinct from activity. Tracking a conversation whose tracked item is Done creates a new open item, and repeating Track returns that item | Core chat activity and Work records | component and real Core browser |
| Agent initiative | Eligible turns name the Work tools without a timed check-in prompt | Core tool catalog and turn instructions | service and gateway |
| Agent roster | An eligible agent can read its project's live working and waiting conversations and any linked open Work item, even when Work posting or peer messaging is off | Core chat turns, sessions, and Work items | service, API, provider, and gateway |
| Live updates and navigate | Core signals saved Work changes and chat activity transitions; the board and timeline refresh without polling and survive reload and deep links | Core change feed, URL, and Core database | real Core browser |
| Retry | A repeated request ID returns the same saved item or update | Core entity IDs | service and API |
| Link and check in safely | Linking an existing item writes at the revision it read, so a concurrent claim is reported, not overwritten; the operator's chosen check-in status survives live updates, and an untouched status keeps Core's latest; a blocker saves Blocked, and the agent and Butler check-in tools say so | Core `WorkItem` revision and `WorkUpdate` | component and service |
| Import | An authenticated batch creates projects, tasks, and one source update per task; a retry returns the same records | Core project, Work item, and update IDs | API and real Core |
| Group projects | Existing projects can be linked to a parent without overwriting tasks; the Work page nests children, searches names, and shows parent rollups | Core project parent ID | API, component, and real Core browser |
| Find imported work | The overview pages Work items, uses one active-agent query, and lets the operator search a large project list | Core list routes and UI query | component and browser |
| Agent pages Work | An eligible agent can follow `next_offset` until null; every list result fits the provider model bound, and `work_get`/`work.get` can read a full description in chunks | Core Work records; per-call offset | provider and gateway |
| Work stages | A project saves an ordered stage list (name, key, flag when empty, entry criteria), optional item kinds (parent kind, stage range) and outcomes (final or not) at its revision; Core derives the project stage from its most advanced open item; final outcomes close an item at its stage with a reason, and a parent stays open while a child is; items carry a stage key set on create, edit, check-in, or import; All projects shows each project's stage counts, gaps and Missing a stage / Blocked filters; the board groups by stage from the URL | Core project `work_stages`, item `stage`; URL owns grouping and focus | service, API, component, and real Core browser |
| Disable Work posting | The gateway refuses Work writes and stops advertising list/get/create/check-in after a session reconnects; the read-only roster remains available | Core project setting | gateway and API |

The built-in session MCP gateway supplies `work.list`, `work.get`, `work.create`, and
`work.check_in` to managed harness agents. Provider-chat agents receive equivalent
Core-owned tools through their normal tool broker. Both paths use the same Work
service. A parent agent can pass a directly linked child project's name to
`work.list` or `work.create`, then check in to an item returned for that child.
An agent starts `work.list`/`work_list` without `offset`, then passes each returned
`next_offset` to the next call, repeating `project_name` for a child, until
`next_offset` is null. A list page contains compact item summaries and a
description preview. To read an item's complete description, it calls
`work.get`/`work_get` with `item_id`, then follows `next_description_offset`
until null. Both reads are bounded to fit a provider result. Offsets describe
the current newest-first list; when concurrent creation changes that list,
the agent restarts from offset zero if it needs a consistent fresh view.
The gateway derives the actor from the active turn and verifies the direct
parent-child link and both projects' Work settings. Unrelated projects remain
inaccessible. A parent check-in records the source conversation's project so
the Work page opens the correct conversation.
The read-only `work.agents` gateway tool (provider name `work_agents`) is offered
by default to eligible project agents, independently of Work posting and peer
messaging. It returns the same live activity projection as the operator's Work
overview, scoped to the agent's project, plus an assigned or chat-linked open
Work item when one is recorded. An unlinked conversation has no recorded task;
an assignment is not proof of the agent's exact current focus. The tool does
not return transcripts or check-in history and cannot address another agent.
For cloud provider chats, the roster is offered only when the provider privacy
profile permits sensitive results and the operator has granted tool-result
consent for that turn; a plain text turn remains usable without consent.
Nebula names the available Work tools in eligible agent turns. It does not
steer agents for timed Work updates. An authenticated Core event stream signals
saved changes to the Work page. The page refetches authoritative records after
each signal and after reconnecting. It has no timed data polling; Refresh is a
manual fallback.

`WorkItem` describes a task and current status. `WorkUpdate` is append-only and
retains who posted it, when Core received it, and the linked conversation or
mission. A chat goal, mission, or transcript remains its own record. An update
is an activity report, not evidence that a result was verified.

## Operator import

`POST /api/v1/work/import` accepts a bounded batch of generic projects and Work
items. Each project and item has a source-specific external ID. Core derives
stable IDs from the source and those IDs, so a retry creates no duplicate. A
project may instead name an existing Nebula project ID. An optional item update
records a source summary, next step, and blocker. The API stores only the
submitted data in the operator's Core. It does not read local files. Imported
new projects use the normal agent-tools default; importing into an existing
project keeps its current setting. A new project's optional workspace path must name an existing
folder on the Core host and is resolved before any batch write. Existing
imported records keep their title, description, and status on retry, so later
agent progress is preserved; only a supplied stage is resynced (see Work stages). A batch can be retried after a partial failure.

A new imported project may specify `parent_engagement_id` for an existing parent.
For projects already in Core, `PATCH /api/v1/work/projects` accepts up to 100
`project_ids`, an optional `parent_engagement_id`, and an optional
`work_enabled` value. It changes only these fields, checks for missing projects
and hierarchy cycles, and commits each batch atomically. A repeated batch is a
no-op. The Work page groups child projects beneath their parent, shows parent
task counts across descendants, and searches child names with parent context.

## Work stages

A project may define up to 12 ordered stages (`PATCH
/api/v1/engagements/{id}/work/stages` with the full list and optional
`expected_revision`). Each has a key (`[a-z0-9][a-z0-9_-]*`, up to 64
characters), a label, and `flag_when_empty`. Stage names are the operator's
own project data: Nebula ships no stage presets, and its tests use neutral
names. The editor derives a new stage's key from its name and never changes a
saved key, so items keep their stage; an item whose key is no longer listed
shows under Other stage.

A subproject without stages of its own uses its nearest parent's, so a
portfolio defines its stages once on the parent. Saving stages on a subproject
gives it its own list, starting from the inherited keys. A parent that has
subprojects and no items of its own is a container: All projects shows its
subprojects' stage cells, not its own, and never lists it as missing a stage.
This keeps one write on the parent instead of one per subproject, each of
which is a project command that starts that project's worker.

A parent's Work page shows **Subprojects by stage**: for each of its stages,
how many direct subprojects have any item in that stage, and how many of those
are blocked, active (in progress or in review) or not started, or that all are
done. A flagged stage that no subproject has reached reads None yet. Counts are
subprojects, not items. Selecting a stage filters the Subprojects list to the
subprojects that reached it, or with Not yet to those that have not; the URL
holds the choice (`substage`, `subreach=missing`), so it survives reload. The
roll-up reads Core's shared item listing (`GET /api/v1/work/items`), which
wakes no subproject's worker.

An item's optional `stage` is set on create, by `PATCH` (null clears it), or
by a check-in's `stage`, which moves the item with the update and is recorded
on it. Agent `work_list` results include the project's effective stages, and
`work_create`/`work_check_in` accept a stage key. Butler uses
`nebula.work.work_stages` and `nebula.work.set_work_stages`.

All projects shows one cell per stage: open (not Done) items, and a detail of
blocked, in review, in progress, or not started counts. A flagged stage that
no item has reached shows as a gap ("None yet"); Missing a stage lists those
projects. Each cell opens the project's board grouped by stage
(`?group=stage&stage=<key>`). Projects without stages keep their status row.

### Kinds, outcomes and the derived project stage

Stages can carry optional entry `criteria` (up to 500 characters): what must
be true for an item to be there. Agents receive them with the stages. The same
`PATCH .../work/stages` also takes optional `kinds` and `outcomes` lists, up
to 12 and 16. A list that is left out keeps its saved value; clearing the
stages clears all three. Like stage names, kinds and outcomes are the
operator's own data. Nebula ships no presets, and its tests use neutral names.

- A **kind** (key, label, description) names a type of item, such as a track
  and the candidates under it. It can name a `parent_kind` and a
  `first_stage`–`last_stage` range. An item of that kind must sit in its range
  and under an item of the parent kind. Kinds cannot form a cycle. Kind bounds
  must name listed stages, so a stage a kind still uses cannot be removed.
- An **outcome** (key, label, `final`, `tone`) records how an item ended. A
  final outcome sets the item to Done at its current stage, so the record
  shows where it stopped. It needs an `outcome_reason`. A non-final outcome,
  such as paused, leaves the item open. Clearing the outcome (`outcome: null`,
  or a check-in's `reopen: true`) reopens a closed item.

Items gain `kind`, `parent_item_id`, `outcome` and `outcome_reason`. When the
project (or the ancestor whose stages it uses) defines stages, Core refuses
any stage, kind or outcome key it does not list (422). This applies only when
a key changes, so existing items keep loading. A parent cannot take a final
outcome or be set to Done while one of its items is open; Core returns 409 and
names up to five of them. An open item cannot be added under a closed parent
(422). Every stage or outcome change, from any source, records a
history update ("Stage: A → B.", "Outcome: Label — reason.", "Reopened (was
Label).") with `previous_stage`, `outcome` and `previous_outcome`. That history
is the audit trail of how work moved.

A project's stage is never set by hand. `GET
/api/v1/engagements/{id}/work-stage-rollup` derives it from the open items of
the project and of its subprojects that use its stages. The stage is the most
advanced stage any open item holds. The response also gives the items at that
stage (`leads`), per-stage and per-kind open and closed counts, and `finished`
(items exist and none is open). Closed items never move the stage, so a
candidate that ended at a late stage does not make the project look further
along. Core counts with one grouped read, never by loading items. The board
shows the result as a **Stage:** chip.

On the board, Group: Stage can filter by kind (`?kind=`) and show closed items
(`?closed=show`), dimmed and with their outcome. Cards name their kind, outcome
and parent. The item drawer limits the Stage list to the item's kind range and
shows the stage's criteria. Its **Set outcome** panel takes an outcome and a
reason; the panel refuses a final outcome while a child is open. A closed item
shows its outcome, reason and **Reopen**. The stage editor adds criteria per
stage, **Item kinds** (parent kind and stage range) and **Outcomes** (colour
and whether the outcome closes the item).

Agent tools carry the same schema. `work_list` (and the harness gateway's
`work.list`) returns the stages with criteria, kinds, outcomes and the rules.
When a long schema would leave no room for an item in the bounded result, the
list keeps every key, shortens or leaves out criteria, descriptions and, last,
labels, and sets `schema_truncated`.
`work_create` accepts kind and parent, and `work_check_in` and the gateway's
`work.check_in` accept stage, outcome, outcome reason and `reopen`. Butler's
`nebula.work.work_stages` also returns the derived `project_stage`.
`nebula.work.set_work_stages` takes kinds and outcomes, and Butler's item tools
accept the new fields. Butler's edits are recorded as Butler in history. Work
import accepts `kind`, `parent_external_id` (resolved within the same source
project), `outcome` and `outcome_reason`; a re-import that changes any of them
goes through the same rules and history.

An imported item's stage follows its source: each import that includes
`stage` sets it, and an import that omits it leaves the item's stage alone.
An import update without `update_id` is posted once per item; a new
`update_id` posts another update, so a repeated sync can report progress and
status changes.

The import caller maps its own source status and priority values to Nebula's
generic enums. Source-specific conversion and private data stay outside this
repository. After import, the standard Work routes and UI display the saved
projects, items, and updates. `GET /api/v1/work/items` and
`GET /api/v1/work/updates` accept `offset` and `limit` for verification.
The overview pages items in 500-item blocks, searches project names locally, and
limits rendered project rows to 80 at a time. One Core query returns active
agents across projects; the page does not request each project's activity.
