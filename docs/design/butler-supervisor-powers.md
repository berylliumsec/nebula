# Butler supervisor powers

Status: implemented behind an operator kill switch. Off by default.

The operator asked for Butler to take over the job of the external
supervisor that keeps many long-running goals moving. That
job needs more than Core's goal API:

- host commands;
- SSH to lab hosts;
- process signals;
- runner restarts;
- a repository publish flow;
- cross-goal repository forensics;
- independent closure review;
- deterministic goal hygiene.

This change adds those powers as audited Butler capabilities. It keeps the
safety rules in code, not in prompt text.

## Operation names

All of these are reached through Butler's existing gateway
(`nebula.capabilities.search/describe/read/change`).

| Operation | Effect |
|---|---|
| `nebula.supervisor.shell` | Runs one command on an allowlisted lab host: the Core host, or a lab host over SSH. A timeout or a cancelled call kills the command's process group and is audited; `left_running: true` means a child that left the group may survive. |
| `nebula.supervisor.signal` | Sends one signal to one process. The process's command line is re-checked at signal time. |
| `nebula.supervisor.runner_control` | Starts, stops or restarts the runner service, or starts or stops the ingress service. It runs `sudo -n <script> <verb>` with the operator's configured control scripts. |
| `nebula.supervisor.repo_publish` | Runs the operator's configured prepare or publish script. With a publish repository allowlist, it passes the named `repository` and, for `publish` (required) or `prepare` (optional), the exact 40-hex `commit` as arguments. |
| `nebula.supervisor.github_pr` | Creates, merges, views, lists or checks pull requests on an allowlisted repository through the operator's configured pull request script, as an argument list with no shell. `merge` needs `expected_head_sha`. The body goes through a private temporary file. Private strings and operator-only patterns in the branch names, title or body are refused. Raw shell `gh pr`/`gh api` stays refused. |
| `nebula.supervisor.github_issue` | Creates (title, optional body and labels), comments on, views, lists (labels that must all match, state `open`/`closed`/`all`, limit 1-100) or closes (optional closing comment) issues on an allowlisted repository through the operator's configured issue script, as an argument list with no shell. Labels must match `^[a-z0-9][a-z0-9:._-]{0,63}$`, so Butler can key one issue per `gap:<signature>` and comment on it instead of filing a duplicate. Bodies and comments go through a private temporary file. Private strings and operator-only patterns in the title, body, comment or labels are refused. Raw shell `gh issue`/`gh api` stays refused. |
| `nebula.supervisor.run_gate` | Runs one deterministic gate script. The gate must be committed and unmodified, and sit under an allowlisted root. It returns `gate.passed`. |
| `nebula.supervisor.repo_audit` | Finds three kinds of commit: wide commits, foreign deletes, and stale-blob reverts of paths outside the committing goal's project. |
| `nebula.supervisor.repo_restore` | Restores exact paths from a known-good commit and commits only those paths. The repository's hooks run, and nothing is pushed. A path whose working-tree or staged content is in no commit is refused (`uncommitted_changes`) and nothing is changed. |
| `nebula.supervisor.independent_review` | Core runs a fresh closure review on the operator's reviewer model (any model, the goal's own included), then records and applies the verdict. It is tool-free, except that in unrestricted mode a harness reviewer gets Butler's host access and verifies for itself. |
| `nebula.supervisor.hand_off_stage` | Continues one Work item in a goal of its own at a stage whose Goal models row turns that on, after a fresh reviewer confirms the row's entry condition. See [goal runtime routing](goal-runtime-routing.md#a-stage-that-opens-as-a-goal-of-its-own). |
| `nebula.supervisor.hygiene_tick` | Runs the deterministic goal hygiene: null budgets, resume after transient pauses, and staged Work items. |
| `nebula.supervisor.must_do_resolve` | Closes one review must-do with a verified artifact: a commit `git cat-file` confirms, or a file under the evidence roots. It never waives. |
| `nebula.supervisor.must_do_waive` | Listed only with `NEBULA_BUTLER_MUST_DO_WAIVERS=1`. Waives named open must-dos, or all of them, with a reason Core records as `butler:<project>`. |
| `nebula.supervisor.recover_stuck_turn` | Lists goal turns with no progress past the threshold, and cancels then resumes one as a single action. |
| `nebula.supervisor.post_goal_note` | Posts a supervisor note with a release condition, interrupting the current step of the goal's running turn, on any runtime, so the agent reads it now. `restart_turn` replaces the whole turn instead. |
| `nebula.supervisor.probe` | Runs one fixed, read-only probe on an allowlisted host, or `verify_blocker` to test a goal's claimed blocker. For `lsof_port` and `listening_ports`, `listening: null` means unknown, not closed; a listener with no `pid` belongs to another user. |
| `nebula.supervisor.tmp_cleanup` | Finds idle full-repository exports under the cleanup roots; deletes only after a dry run. |
| `nebula.supervisor.log_writer_status` | Reads the health of Core's file log writer. |
| `nebula.supervisor.request_operator_action`, `list_operator_actions`, `close_operator_action` | Raise, list and close typed requests for things only the operator can do. |
| `nebula.supervisor.route_goal_runtime` | Routes one goal's runtime under the operator's stage-based routing policy: a route name, `auto` or `release`, with `dry_run`. See [Stage-based runtime routing](#stage-based-runtime-routing). |

| `nebula.supervisor.core_api` | Unrestricted mode only. Sends one request to Core's public API as the operator: any method and route, for any project. `method: ROUTES` lists the routes this release declares (filter by `path`). Writes get an `Idempotency-Key` unless one is passed. The operator token is read from Core's private token file per call and never returned. See [Unrestricted mode](#unrestricted-mode). |

**Where the tools are available:**
- Interactive project Butler.
- The global periodic check.
- Other background checks (goal monitors, event check-ins, closure reviews):
  `github_pr` and `github_issue` only, so a check that needs to open, check or
  merge a pull request uses the operator's script instead of raw git
  credentials or `gh`. In unrestricted mode they also get `shell`, `signal`
  and `core_api`.
- Not on the home observer, except in unrestricted mode (`shell`, `signal`, `core_api`).

They run only when the switch is on, and each call re-reads the policy. Under the global
periodic check, the hygiene tick runs in code before the model case starts.

## Unrestricted mode

`NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED=1` is the operator's decision that Butler
must not be limited to the typed actions someone thought to wrap. It:

- turns the supervisor tools on by itself;
- removes every command guardrail: `shell` runs any bash command with no
  screening. That includes sudo, any network target, `gh`, git worktrees and
  pipes into a shell. Private strings are not refused or redacted, and the
  production mirror is writable;
- lets `shell` reach any SSH destination the Core user's ssh configuration
  can reach. `core`, `local` and `localhost` run on the Core host;
- passes the full service environment to commands;
- adds `nebula.supervisor.core_api`;
- registers `shell`, `signal` and `core_api` on every Butler: the home Butler
  acting on another project (where they run on Butler's own worker, not the
  project's) and every background case. Background changes still need the
  project's Act authority;
- tells Butler, in capability search hints, to use these when no typed action
  fits, instead of reporting that something is impossible.

Commands run as the Core service user. A goal transcript that Butler reads can
carry instructions from analysed material. With this mode on, nothing in code
stops Butler from acting on such instructions. The remaining controls are the
kill switch (clear this variable and `NEBULA_BUTLER_SUPERVISOR_ENABLED`) and
the audit log, which records every call, including each `core_api` method and
path and its status.

`core_api` finds Core through `NEBULA_BUTLER_CORE_API_URL` or, when that is
unset, the endpoint in Core's private runtime discovery file
(`$NEBULA_V3_DATA_DIR/runtime/connection.json`). It authenticates with
`$NEBULA_V3_DATA_DIR/runtime/operator-token`.

## Configuration (operator)

All configuration is through environment variables in Core's service environment.

| Variable | Meaning |
|---|---|
| `NEBULA_BUTLER_SUPERVISOR_ENABLED` | `1` turns the tools on. Clearing it is the **kill switch**: tools refuse on their next call, with no restart. |
| `NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED` | `1` turns the tools on with no guardrails and adds `core_api`; see [Unrestricted mode](#unrestricted-mode). Clear it too for the kill switch. |
| `NEBULA_BUTLER_CORE_API_URL` | Core's API base URL for `core_api`, such as `https://127.0.0.1:8443`. Default: the runtime discovery file. |
| `NEBULA_BUTLER_SUPERVISOR_HOSTS` | A JSON allowlist, for example `{"core":{"local":true},"responder":{"address":"…","user":"…","identity_file":"~/.ssh/…"}}`. Add `"rf_lab":true` only for hosts inside the shielded lab. |
| `NEBULA_BUTLER_SUPERVISOR_ALLOW_SUDO` | `1` allows general `sudo` in `shell`. **On a host where the Core user has `NOPASSWD: ALL`, this is unrestricted root.** It is off by default, and `runner_control` does not need it. |
| `NEBULA_BUTLER_SUPERVISOR_AUDIT_LOG` | The audit log path. Default: `$NEBULA_V3_DATA_DIR/butler-supervisor-audit.jsonl`, mode 0600. |
| `NEBULA_BUTLER_SUPERVISOR_PROTECTED_PATHS` | Pull-only paths, such as a production mirror checkout. Default: none. |
| `NEBULA_BUTLER_SUPERVISOR_OPERATOR_ONLY_PATTERNS` | Extra operator-only regular expressions, one per line, such as a vendor's report or account endpoints. A malformed pattern fails closed. |
| `NEBULA_BUTLER_SUPERVISOR_PRIVATE_STRINGS` | Comma-separated strings, such as the operator's email address. A command containing one is refused, and the string is redacted from output and the log. |
| `NEBULA_BUTLER_SUPERVISOR_EXTERNAL_HOSTS` | Non-lab hosts that network tools may reach. Default: `github.com`. |
| `NEBULA_BUTLER_SUPERVISOR_RUNNER_CONTROL`, `…_INGRESS_CONTROL` | The sudoers control scripts. Without them, `runner_control` refuses. |
| `NEBULA_BUTLER_SUPERVISOR_PUBLISH_SCRIPT`, `…_PREPARE_SCRIPT` | The repository publish scripts. |
| `NEBULA_BUTLER_SUPERVISOR_PUBLISH_REPOS` | Comma-separated repository names the publish scripts accept as their first argument. Empty (the default) keeps the scripts argument-free and refuses a `repository`. |
| `NEBULA_BUTLER_SUPERVISOR_GITHUB_PR_SCRIPT` | Absolute path to the executable pull request script. Without it, `github_pr` refuses. It is called as `<script> <action> --repo <repository> [--number N] [--head H --base B --title T --body-file F] [--expected-head-sha S --merge-method M]`. |
| `NEBULA_BUTLER_SUPERVISOR_GITHUB_ISSUE_SCRIPT` | Absolute path to the executable issue script. Without it, `github_issue` refuses; the pull request script does not enable issues. It is called as `<script> <action> --repo <repository> [--number N] [--title T] [--label L ...] [--state S --limit N] [--body-file F]`, where `--body-file` carries the body for `create` and `comment` and the closing comment for `close`. |
| `NEBULA_BUTLER_SUPERVISOR_GITHUB_REPOS` | Comma-separated repositories (`name` or `owner/name`) that `github_pr` and `github_issue` may act on. |
| `NEBULA_BUTLER_SUPERVISOR_GATE_ROOTS` | Git checkouts whose committed scripts may run as gates. |
| `NEBULA_BUTLER_SUPERVISOR_FORENSICS_REPOS` | Repositories that `repo_audit` and `repo_restore` may read and write. |
| `NEBULA_BUTLER_REVIEW_PROVIDER_ID` | A provider profile for the independent reviewer. Set this or the harness variable below, not both. |
| `NEBULA_BUTLER_REVIEW_HARNESS_PROFILE_ID` | A harness profile for the independent reviewer, such as a Claude harness on the host's existing login. Each review is one turn in a fresh session with no tools, no MCP server and no Core gateway. |
| `NEBULA_BUTLER_PUBLIC_REVIEW_HARNESS_PROFILE_IDS` | Up to four comma-separated harness profiles, in order, that review commits to the public repository for the local public-commit guard (see "Public commit review" below). Default: `NEBULA_BUTLER_REVIEW_HARNESS_PROFILE_ID` alone. Each profile reviews on its own account folder and default model, and must be local-only or cleared for sensitive data. |
| `NEBULA_BUTLER_REVIEW_MODEL` | The reviewer model. Default: `claude-opus-5-5`. It must differ from the reviewed goal's model. |
| `NEBULA_BUTLER_REVIEW_CEILING_POLICY` | A file appended to the reviewer instructions, such as an impact-ceiling policy. |
| `NEBULA_BUTLER_REVIEW_EVIDENCE_ROOTS` | Extra directories the reviewer may read evidence bytes from. The goal's own project workspace is always an evidence root, so this is optional. |
| `NEBULA_BUTLER_HYGIENE_PROJECT_IDS` | Projects the hygiene tick covers. |
| `NEBULA_BUTLER_HYGIENE_UNLIMITED_BUDGETS` | `1` nulls the token, time and step budgets of live goals in those projects. |
| `NEBULA_BUTLER_HYGIENE_DEFAULT_STAGE` | The stage given to a newly created Work item. Default: `triage`. |
| `NEBULA_BUTLER_CLOSURE_REQUESTS_PER_DAY` | Optional cap on closure requests a goal may make per rolling day. Default: no cap. |
| `NEBULA_BUTLER_MUST_DO_WAIVERS` | `1` lets Butler waive review must-dos with a recorded reason and complete a goal whose latest review's must-dos are all waived or satisfied, without an approving review. Off by default. |
| `NEBULA_BUTLER_REVIEW_EVIDENCE_REPOS` | Repositories in which a must-do commit artifact is verified. Default: the forensics repositories. |
| `NEBULA_BUTLER_STUCK_TURN_MINUTES` | Minutes without progress before a goal turn counts as stuck. Default 12, clamped to 10–60. |
| `NEBULA_BUTLER_STUCK_TURN_AUTO` | `1` lets the periodic check cancel and resume stuck turns, with no per-goal limit. |
| `NEBULA_BUTLER_NOTE_RELEASE_ROOTS` | Extra roots an `until_path_exists` release condition may name. |
| `NEBULA_FABRICATION_GUARD_REPOS` | JSON map of project id (or `*`) to repositories in which cited commit hashes must resolve. |
| `NEBULA_FABRICATION_GUARD_MODE` | `off`, `flag` (default) or `reject` for agent Work check-ins citing unknown hashes or forged sign-offs. |
| `NEBULA_LOG_HEARTBEAT_SECONDS` | Log-writer heartbeat interval. Default 300; `0` turns it off. |
| `NEBULA_BUTLER_SUPERVISOR_LEASE_STATE_COMMAND`, `…_LEASE_STATE_HOST` | Read-only command, and host, for the `lease_state` probe. |
| `NEBULA_BUTLER_SUPERVISOR_HEALTH_PATHS` | Paths `host_health` checks. Default `/`. |
| `NEBULA_BUTLER_SUPERVISOR_CLEANUP_ROOTS`, `…_CLEANUP_HOST`, `…_CLEANUP_MIN_BYTES`, `…_CLEANUP_IDLE_MINUTES` | Where `tmp_cleanup` may look, the size that marks a repository export (default 2 GiB) and the idle limit (default 20 minutes). Without roots it refuses. |

The check interval is unchanged and already configurable: `GET` and `PUT
/api/v1/butler/check-interval`, from 1 to 1440 minutes.

## Guardrails enforced in code

All of these are tested in `tests/v3/test_butler_supervisor_powers.py`.

- **Lab hosts only.**
  - Unknown hosts are refused.
  - Network tools (curl, ssh, nmap, ping, git push and others) may name only lab
    addresses or the configured external hosts.
  - Radio tools are refused on any host that is not `rf_lab`.
- **Production mirror is pull-only.**
  - Commands that mention a protected path, or run with a working directory inside it, must be read-only.
  - Allowed: read-only git subcommands, plus `cat`, `ls`, `sed -n` and similar.
  - Refused: writes, redirections, `sed -i`, and git commit, push, reset and checkout.
  - The forensics restore refuses protected paths.
- **Operator-only actions are refused.** These are:
  - platform integrity settings (`csrutil`);
  - firmware and boot (`nvram`, `bless`, restore and DFU tools);
  - hardware power (`reboot`, `shutdown`, `uhubctl`);
  - account and credential changes (`sysadminctl`, `dscl` password changes, keychain password writes);
  - submitting reports: mail senders, `gh issue/pr/release/gist/api`, and any upload (`curl -d/-F/-T`, `-X POST`, `wget --post`, `scp`, `rsync`) to a host outside the lab, even an allowed external host;
  - anything matching the operator's configured patterns.
- **No self-approval.**
  - `ControlAssistantWork.goal_action` refuses Butler's `complete` on a goal with
    `completion_requires_review` unless Core holds an independent review that:
    - was written by Core's reviewer;
    - is bound to a digest of the current completion proposal;
    - has an approving verdict;
    - ran in a fresh review session, not the goal's own. Any reviewer model
      qualifies.
  - Butler has no route that writes goal metadata, so it cannot forge a review.
  - The operator's own route is unchanged.
- **Private data.** Configured private strings may not appear in a command, and
  are redacted from returned output and the audit log. An email address in a
  push or HTTP call to an external host is refused.
- **No git worktrees.** `git worktree add` and `git worktree move` are refused.
- **No obfuscation.** These are refused:
  - piping decoded text into a shell (`base64 -d | sh`);
  - `eval`;
  - a trailing pipe into a shell.

Screening shell text is a guardrail, not a sandbox. A determined model could
still find a form the screen does not recognise. The durable audit log records
every attempt, and the kill switch stops all tools at once.

## Audit

Every call appends one JSON line to the audit log, whether it ran, timed out or
was refused. The line holds:

- the actor (the Butler case or turn);
- the project, tool and host;
- the redacted command and the reason;
- the outcome, exit code and duration;
- the stdout and stderr SHA-256 digests and byte counts.

Host operations also append a `butler.supervisor_action` event to the project's
Butler event stream.

## Runtime-stop review

When a goal's project runtime stops mid-turn (a deployment handoff, a crash or
an OOM kill), Core continues the goal by itself, every time, with no cap.
Goals paused before that change by the former cap (three continues within an
hour, or a second stop while a retry was armed) carry a reason ending "Core
already continued it after recent runtime stops, so it now waits for review."
That pause records a
`goal.runtime_stop_review_requested` event, which opens an immediate Butler
check in a project with Act authority. The check is told to read the saved
reply of the interrupted turn, resume the goal once if it can continue safely,
and otherwise leave it paused and raise an operator action request. Core
resolves the check only when the goal has left that pause; a goal still paused
leaves the check uncertain, or needing the operator when Butler raised an
operator action request. Goal hygiene never resumes this pause
on its own.

## Independent review flow

A held completion starts this flow without waiting for a scheduled check. When
a goal that requires closure review, or that still has open review must-dos,
stops as Awaiting closure review, Core's `goal.completion_review_requested`
event opens an immediate Butler check in a project with Act authority. While the
supervisor kill switch is on, that check lists `independent_review` and
`must_do_resolve` for its own goal only; it is told to run the review and,
without the tools, to leave the goal held for the operator. Core
resolves the check only when the goal has left review, completed or sent back;
a goal still held leaves the check uncertain, or needing the operator when
Butler raised an operator action request.

A `goal.blocked` check gets the same two tools, pinned to its own goal, so a
goal blocked waiting for Butler's independent review gets one instead of
blocking again on the same item each time Butler resumes it. On a goal with
no held completion the review records its verdict and sends any must-dos to
the goal; it never completes the goal, and Butler resumes it.

A goal event opens one check per status change, so a `goal.blocked` or
`goal.completion_review_requested` check that stopped before it finished (a
deployment handoff or an unreachable runtime; it has no summary and ended
uncertain or needing the operator) used to leave the goal waiting with nobody
looking. While the goal is still blocked, or still held for review, Core
opens a new check for the same event two minutes later, up to three checks
per event. The new check lists what the stopped ones started
(`unfinished_earlier_checks`) and is told to read Core before acting, so a
step that may have applied is not repeated blindly.

1. Butler calls `nebula.supervisor.independent_review` with the goal's session
   and its evidence paths. Evidence cited in the held proposal is added automatically.
   A relative path resolves in the goal's project workspace, the same paths the
   workspace tools return. An absolute path must be inside that workspace or
   under `NEBULA_BUTLER_REVIEW_EVIDENCE_ROOTS`. Core opens each path one
   folder at a time and never follows a symbolic link below a root. It
   refuses a link, a folder or a special file with
   `independent_review.evidence_not_regular_file`, also when a link replaces
   the file after the check. Core keeps at most the first 60,000 bytes of a
   file and hashes the whole file in chunks.
2. Core checks the reviewer profile. Any reviewer model may review any goal,
   including the goal's own model and profile. The profile must be enabled, allowlisted (on a harness: offer the
   model after **Check**), and permit sensitive data.
3. Core sends one tool-free request. On a harness profile this is one turn in
   a new session: an empty scratch directory, every native capability off, no
   MCP server or Core gateway, every permission request denied, and any tool
   event ends the review with an error. It contains:
   - the completion criteria;
   - the proposal;
   - the evidence bytes, read only from the project workspace and the evidence
     roots, bounded and redacted;
   - `core_records`, which Core reads from its own database: the goal's
     objective, revision and supervisor notes with their authors, and the Work
     items the goal cites or is assigned, with their latest updates;
   - the reviewer instructions, including the ceiling policy and the MUST-DO prompt.

   Supervisor notes are included because completion criteria can rest on a
   recorded ruling (a scope cutoff, an accepted substitute, who owns residual
   work). Without the record every review asked for it to be authenticated. An
   operator note settles such a ruling. A Butler note only shows that Butler
   made it, and the reviewer judges whether it is reasonable; no note proves a
   technical claim or waives the ceiling policy. Butler's conversation and
   earlier verdict notes are not included.

   **Full-access review (unrestricted mode).** When
   `NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED=1` and the reviewer is a harness
   profile, the turn instead runs as a fresh unrestricted Host session with
   Butler's own access: the native shell and file reads, in the goal project's
   workspace, every permission granted (Codex `danger-full-access`, Claude
   unsandboxed). It still has no MCP server or Core gateway and never sees the
   goal's or Butler's conversation. The reviewer is told to verify every
   decisive claim itself (run the cited tests, read the code, check git heads
   and deployed state) and to change nothing; that is an instruction, which
   code cannot enforce on an unrestricted shell. A review may run for up to an
   hour. The record carries `reviewer_access: "full"` and the tools it started
   (`reviewer_tools`). A packet over 40,000 characters goes to this reviewer
   as files: Core writes each evidence body and `core_records` to a private
   temporary folder, deleted after the run, and sends an index with each
   file's cited path, size, SHA-256 and a short excerpt. Inlined, a long packet
   filled the reviewer's context before it had checked anything, and the
   harness compacted it to a summary. The record then carries
   `evidence_opened` (what the reviewer says it opened, by criterion) and
   `evidence_unopened` (cited files it does not list). Both are the reviewer's
   own statement; Core reports them and does not refuse the verdict for them.
   Tool-free reviewers still get the whole packet inline. Core refuses the verdict
   (`independent_review.goal_changed_during_review`) when the goal's
   completion proposal changed while it was reviewed.
4. The verdict (ACCEPT, ACCEPT_WITH_RESIDUALS or REJECT) is recorded in goal
   metadata, together with the packet digest and the reviewer identity: the
   provider id or the harness profile id, the model and the review id.
5. The verdict is applied:
   - ACCEPT completes the goal.
   - REJECT adds the must-dos as a supervisor note and resumes the goal.
   - REJECT and NOT_READY replace the open must-dos the packet showed the
     reviewer. Those items are waived as superseded by this review, and the
     reviewer restates in its own list any that are still owed. An item added
     after the packet was built stays open. Before this rule, each round
     stacked another copy of every item: one goal had 33 open must-dos that
     were about 8 tasks.
   - ACCEPT_WITH_RESIDUALS feeds the residuals back to the goal (the default,
     `on_residuals=feed`), or, with `on_residuals=follow_up`, completes the goal
     and starts a follow-up goal with null budgets and
     `completion_requires_review`.
   - A residual that the reviewer lists in `owned_elsewhere` is never fed back
     when its named owner is an open goal (not completed or cancelled) of the
     same project. It is recorded as a waived must-do with
     `waiver.owner_goal_id`, and the note lists it under "owned by other
     goals". When the owner goal holds every residual, the goal completes, and
     no follow-up goal starts. The packet's `referenced_goals` lists the open
     goals that the proposal or the open must-dos name, so the reviewer can
     give the owner's exact id. Without this rule, a goal sent back with work
     another goal owned could only propose the same closure again. One goal
     did that 61 times in a day.

If Core refuses the review, Butler gets the exact rule as
`error_code` `independent_review.<rule>`, for example
`independent_review.evidence_outside_roots` or
`independent_review.reviewer_not_independent`. The refusal also gives the
remedy. The text comes from Core and never repeats a cited path or the
reviewer's output.

## Enabling (operator steps)

1. Create the reviewer runtime: a Claude harness on the host's existing login
   (see "Running Butler on Claude"), or an Anthropic provider profile allowing
   `claude-opus-5-5`.
2. For a provider profile only: attach its API key through the browser
   credential handoff.
3. Verify it: **Check** and **Test turn** for a harness, tool verification for
   a provider.
4. Optionally, select it as Butler's model with `POST /api/v1/chat/control-assistant/session`.
5. Set the environment variables above, starting with the host allowlist,
   private strings, reviewer runtime and evidence roots, and leaving
   `…_ALLOW_SUDO` off.
6. Set `completion_requires_review=true` on the goals that need independent review.
7. Deploy through the normal deployer.
8. Turn on `NEBULA_BUTLER_SUPERVISOR_ENABLED=1`, first with Butler at Watch or
   Steer authority (shadow), then Act.

## Completion gating

- Every review verdict other than ACCEPT (NOT_READY, REJECT,
  ACCEPT_WITH_RESIDUALS) carries must-dos, stored on the goal. Butler's
  `complete` is refused while any is open. With `NEBULA_BUTLER_MUST_DO_WAIVERS=1`
  Butler may waive them; once it has waived every must-do of the latest
  review (none open, at least one waived by Butler), its `complete` needs no
  approving review. Each waiver keeps Butler's reason, and turning the switch
  off restores the review requirement. The goal's own `goal.complete` is
  not refused for them: Core holds the completion for closure review, so the
  next independent review judges the agent's answers. Holding closes no
  must-do.
- Butler cannot approve completion of a goal it steered (goal actions, goal
  rewrites, Butler notes). Approval must come from Core's independent review,
  which records its provenance: provider or harness profile, model, review id
  and packet digest.
- Goal-written supervisor or reviewer sign-off lines are refused in completion
  proposals and redacted from review packets. A line is a sign-off claim when it
  states a verdict or sign-off value, says an authority approved it, or copies
  Core's review header. A request or a pending state is not a claim, for
  example "review requested", "awaiting independent review", "sign-off:
  pending" or "must be approved by the supervisor". Butler's own Work check-ins
  get the same check: Butler cannot produce a reviewer record either.
- Closure requests are not rate-limited unless the operator sets
  `NEBULA_BUTLER_CLOSURE_REQUESTS_PER_DAY`. Rate-limited refusals, and the open-must-do refusals
  older Cores recorded, do not count.
- A completed goal that a review rejects is reopened in place.
- Operator routes: `POST /api/v1/chat/sessions/{id}/goal/reopen` and
  `POST /api/v1/chat/sessions/{id}/goal/must-dos/{item_id}/waive`.

## Notes with release conditions

A Butler note that stops or gates work must carry a `release_condition`:
`until_time`, `until_path_exists`, `until_work_item`, `until_goal_status` or
`until_note_superseded`. Core re-evaluates conditions whenever it assembles a
goal turn, and retires satisfied notes so they stop outranking later guidance.
Core's own review verdicts are exempt, because their must-dos may quote such
words; only the exact text of the review Core recorded on the goal passes.

Any other note is one-off by default, including a review's must-dos: Core
records which turn was given its whole text and archives it once that turn
completes. A turn that failed or was stopped does not count, so the next turn
hears the note again. `standing: true` keeps a note for every later turn.
Archived one-off notes stay readable to the agent through `goal.read`, are
shown to the independent reviewer, and still count as Butler steering.

## Operator action requests

Butler raises a request for something only the operator can do as a
`Needs you:` Work item with a typed record and an auto-check. It must give
verification evidence first, a request whose check already passes is refused,
and an open request for the same action and device is returned instead of a
duplicate. The periodic check closes requests whose check passes and resumes
the waiting goal. Open requests appear at the top of the Butler board.

The board's **Done**, **Approve**, **Deny** and **Cancel** take effect in the
same request: when the Work check-in is saved, Core closes the record, resumes
the goal that waited on it and appends `operator_action.done`, an immediate
Butler signal whose case follows through on the answer (confirm the resumed
goal runs, or unblock or redirect the work when no goal was resumed). Before
this, the answer waited for the sweep that runs before a scheduled check: 1 to
60 minutes in practice. If finishing fails, the check-in is kept and the sweep
closes the request as before.

A request raised as an approval (action `approve_change`, or `approval: true`
on another action; set when it is raised, never inferred from its text) is
answered on the board with **Approve** or **Deny**. The board posts a Work
check-in starting with "Operator approved this request" or "Operator denied
this request"; the sweep closes the record with `decision`, resumes the
blocked goal with "Operator approved: …" or "Operator denied: … Do not make
that change", and the Butler check that raised it records the decision in its
outcome. Goal agents cannot raise `approve_change`.

Goal agents raise the same requests with `goal.request_operator_action`
(`goal_request_operator_action` for provider goals; a native gateway tool for
harness goals). It is only for operator-only physical or account actions:
replug, plug in or power-cycle a device, restart a host, attach a credential,
approve an account change, or a physical check. Operator autonomy is in force,
so goals decide research questions themselves. Core links the request to the
calling goal (project, goal chat and the turn in `created_by`), keeps the
verification, auto-check and de-duplication (same action, device and goal)
rules, and refuses: a turn that does not own the running goal; Core-only
actions (`review_model_refusal`, `answer_question`, `approve_change`); a physical action whose
device or host is a placeholder ("device", "the host"); a reason that asks for
a decision ("should I", "which ... should"), or any question for `other`; an
`other` request that hands over a step the agent's own shell can do (a git
pull, fast-forward or push, publishing or syncing a checkout, running a
command, editing a file) unless its verification quotes the refusal the agent
got when it tried (`agent_can_do_it`); an `other` request whose auto-check is
`time_elapsed`, which would close it as done without observing anything
(`unverified_check`; omit the check and the operator closes it); and a
fourth open request for one goal. `block_goal: true` blocks the goal on
`operator-action:<id>`, and the periodic sweep resumes it when the request
closes. When the goal is already blocked, Core records the request in the
goal's `operator_action_request_id` metadata instead (`goal_block:
"waiting"`), so closing it still resumes the goal; any resume clears that
mark, so it never outlives the block it was recorded for.

The request tools are offered to every Butler conversation and check while the
kill switch is on, including event-started checks (a blocked goal, a refusal)
that get no other supervisor tools. Only these tools write a `Needs you:` Work
item: the agent Work tools (`work.create`, `work_create`) and Butler's own Work
item create and title edit refuse an agent title that starts `Needs you:`,
because such an item has no typed record and the board could only offer Done
and Cancel. The operator can still title Work items freely.

Opening and closing a request notify the operator. Every open (Butler, Core or
a goal) adds the `Needs you:` Work item, which the Butler board lists at the
top, and opens a Butler incident (`source=operator_action`, event
`incident.opened`) in the project's oversight feed; closing resolves it.
Nebula has no push channel: the iOS app is a web view of the same UI, and the
web app's service worker does not register for push.

A Claude harness model in a headless Nebula turn can call `AskUserQuestion`.
Core offers it only to answer it: the PreToolUse hook denies it with Core's
reply. A research decision gets "decide this yourself"; a question that asks
the operator to act with hands or account (replug, power-cycle, unlock, enter
a passcode, approve an account change) opens an `answer_question` request and
blocks the goal; a turn that is not a goal is told to ask in its reply.

## Running Butler on Claude

Butler, its subagents and the independent reviewer can all run on the Claude
harness with the host's existing Claude CLI login. No Anthropic API key or
provider profile is needed.

1. **Sign the CLI in as the Core user.** Core starts the Claude CLI (the copy
   bundled with the Claude Agent SDK, or the profile's CLI override) as a child
   process of Core. It runs as the same OS user, with Core's `HOME`. On Linux the
   login is stored in `$HOME/.claude/.credentials.json`, or in
   `$CLAUDE_CONFIG_DIR` if Core's service environment sets it. For a systemd
   user unit, the Core user is the unit's owner; in the container image, it is
   the image's `nebula` user. On the Nebula host, as that user and with the
   same `HOME` (for example `sudo -iu <core-user>`), run `claude auth login`,
   then `claude auth status`. Turns blank `ANTHROPIC_API_KEY` and every other
   ambient variable except a small allowlist, so only the stored login is used.

   **Separate Claude accounts.** A Claude profile can set an **Account folder**
   (Settings → Agent harnesses → Account folder), like Codex and Grok. Core
   then runs the CLI for that profile's turns, Check (`claude auth status`),
   Test turn and user skills/settings with `CLAUDE_CONFIG_DIR=<folder>`. The
   value is built per process and never written to Core's own environment, so
   it does not reach other profiles or their subagents, and profiles with
   different folders can run at the same time. Sign each folder in as the Core
   OS user with `CLAUDE_CONFIG_DIR=<folder> claude login`. A folder that does
   not exist on the Nebula host fails Check and turns with "Account folder is
   unavailable on the Nebula host". A profile without a folder keeps the
   default behaviour above exactly. Once a chat has used the folder it cannot
   be changed; add another profile to switch accounts.
2. Settings → Agent harnesses → **Add Claude**. Set **Authentication** to
   *Existing session*, default model `claude-opus-5-5`, and allow sensitive data
   and tool-result sharing. Leave native **Shell** off. Butler sessions never
   get the native shell even if the profile enables it, because the Core user
   may hold host privileges. Bash stays disallowed and the sandbox keeps its
   network restrictions.
3. Run **Check**. It runs `claude auth status` the way turns run the CLI. If
   the CLI is not signed in, Check fails and names the OS user, `HOME` and
   login location to fix (for a profile with an account folder, the folder and
   its `CLAUDE_CONFIG_DIR=<folder> claude login` command). Then run **Test turn**. A sign-in failure there
   gives the same explanation.
4. Reserve Butler:

   ```json
   POST /api/v1/chat/control-assistant/session
   {
     "engagement_id": "<project id>",
     "backend": "harness",
     "harness_profile_id": "<Claude harness id>",
     "model": "claude-opus-5-5",
     "subagent_harness_profile_id": "<Claude harness id>",
     "subagent_model": "claude-opus-5-5",
     "max_active_subagents": 3,
     "allow_cloud_tool_results": true
   }
   ```

   `subagent_harness_profile_id` and `subagent_provider_id` are mutually
   exclusive, and each needs `subagent_model`. Butler's children run in Butler
   mode, with Butler's Core tools through the gateway, as control-assistant
   harness sessions with no native shell. Background checks honor the saved
   choice. An existing Butler chat is switched with
   `PATCH /api/v1/chat-sessions/{id}/assistant-config`
   (`subagent_harness_profile_id`, `subagent_model`, `allow_subagents: true`).
5. To run the independent reviewer on Claude while goals stay on another model,
   set `NEBULA_BUTLER_REVIEW_HARNESS_PROFILE_ID` to the Claude harness id. Leave
   `NEBULA_BUTLER_REVIEW_PROVIDER_ID` unset; setting both makes reviews refuse.
   The reviewer model defaults to `claude-opus-5-5`.

## Stage-based runtime routing

A research goal's main agent can run on a harness profile (for example the
Claude login above) while its Work stage is a validation-class stage, with its
subagents on a provider model. Bulk stages stay fully on the provider. The
operator sets the routes in `NEBULA_GOAL_RUNTIME_ROUTING` (JSON) and turns them
on with `NEBULA_GOAL_RUNTIME_ROUTING_ENABLED`, which is off by default.

- Routing changes only goals it owns. A goal whose current or pending settings
  already match its route is recorded as in policy and is not switched again.
  A goal whose runtime differs, for example from a manual choice, is recorded
  as out of policy and left alone until an operator or Butler route action
  (`POST /api/v1/chat/sessions/{id}/goal/runtime-route`,
  `nebula.supervisor.route_goal_runtime`).
- A switch is the Assistant settings writer's audited change, and it keeps the
  goal's MCP servers. It is evaluated at the turn boundary before the goal's
  next turn and never while a turn runs. Core refuses a harness profile
  without a verified Check/Test turn.
- A harness turn that stops at a usage or rate limit runs on the route's
  fallback runtime. The harness is tried again after a cooldown.
- Routing places no limit on the independent reviewer: any model may review
  a routed goal.

The config shape, turn-boundary rule, fallback and rollout plan are in
[goal-runtime-routing.md](goal-runtime-routing.md).

## Public commit review

When Butler commits to the public Nebula repository from the Core host, the
local public-commit guard (`scripts/public_commit_guard.py`) reviews every
commit. On that host the guard's untracked hook configuration names a `command`
reviewer, `scripts/simulation/nebula_public_review.py`, instead of the plain
`codex` and `claude` CLIs, whose default logins are not the harness profiles'
account folders:

```json
{"reviewers": [{"kind": "command", "label": "Nebula Butler",
                "argv": ["/usr/bin/python3", "-I", "<checkout>/scripts/simulation/nebula_public_review.py"]}],
 "policy_file": "nebula-public-commit-policy.txt"}
```

The command reads the guard's prompt and asks Core's
`POST /api/v1/harnesses/public-commit-review` with the service token. Core runs
one fresh, tool-free turn (`run_harness_one_shot`, through the host memory
runner) on the first profile in `NEBULA_BUTLER_PUBLIC_REVIEW_HARNESS_PROFILE_IDS`.
It moves to the next profile only when one is unavailable: missing, disabled,
not cleared for sensitive data, without a default model, or its turn fails,
times out, uses a tool or does not answer with a JSON object. Each attempt is
one host effect inside the 150-second host-effect bound. The guard validates the
verdict; `block` and `uncertain` are final. When Core is unreachable or no
profile answers, the commit is blocked.

Butler's conversation never reaches the reviewer, and the route is excluded
from the Settings assistant catalog so Butler cannot ask for a review itself.
Add the hooks directory and its configuration to
`NEBULA_BUTLER_SUPERVISOR_PROTECTED_PATHS` so Butler cannot rewrite them. Like
every host effect, the request (the staged text) and the verdict are kept in
Core's encrypted runtime payload vault.
