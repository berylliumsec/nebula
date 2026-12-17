# Branch, validation, and pull request workflow

## Start from current main

Run `git fetch origin` before designing, planning or answering a question about
Nebula, and use `origin/main` as the source of truth (`git show
origin/main:<path>`, or a worktree based on it). Never pull into a checkout that
holds another task's branch or uncommitted changes. If the fetch fails, say the
work or answer may be based on stale code.

## Isolate the change

Start each implementation on a task-specific branch. Create a separate worktree
when the current checkout has unrelated changes or concurrent work; leave those
changes untouched. Base the branch on the intended merge target and check for
upstream changes before opening the pull request. Keep the diff limited to the
requested work.

## Keep Nebula fast

Do not add Nebula-side throttling, backoffs or pause-after-N blockers; remove
them where you find them. Containment belongs in Mercury. See the
[fast pace, minimal restrictions rule](no-throttling.md).

## Validate an operator-facing change

Exercise the changed workflow with representative synthetic data. Reuse a
local seeded fake-Core preview for UI checks when it serves the candidate
bundle and its fixtures cover the scenario. Use a dedicated fixture or an
allocated test scope for changes that write data. If the preview serves an
older build, launch an isolated fixture for the candidate. Record the fixture
type and seeded scenario with the validation results. Use the seeded candidate
Core below to verify server behavior, durable state, pairing, and LAN behavior.

For each new feature or fix that changes a workflow reachable through Nebula,
start a disposable Nebula Core instance bound to a non-loopback LAN address on an
available port. Give it an isolated temporary data directory and seed it only
with synthetic projects, sessions, files, and credentials. Use inert local
provider or harness fixtures where the workflow needs them. Never point this
instance at an operator's real data, a running installation, or production
services. Keep normal pairing and authentication enabled and restrict access to
the test LAN.

Exercise the changed journey through its actual entry point and visible result.
For UI changes, serve the candidate production bundle from that instance and
verify its build identity. Check the relevant success, failure, retry, refresh,
and reconnect steps with the synthetic data. Use the local test selection rule and
the product-quality skill to choose the test layers and browser/device
profiles. Record the LAN origin, build, fixture, exact commands, outcomes, and
any unavailable gate. Stop and remove the temporary instance and data after
capturing evidence. A mocked browser response alone does not validate the
real-Core journey.

For documentation-only or workflows that cannot run in a Nebula LAN instance,
record why this validation does not apply. Do not invent a passing LAN result.

## Pull request and merge

Nebula has no CI test workflows. The flow is branch, pull request, admin merge:

1. Run the tests you judge necessary locally (see the
   [local test selection rule](test-selection.md)).
2. Review the final diff, then commit and push the task branch.
3. Open a pull request that describes the operator journey, the tests you ran and
   their outcomes, the LAN evidence where it applies, and the remaining limitations.
4. Admin-merge it: `gh pr merge <number> --squash --admin`.

Do not wait for, or describe, CI test results; none run. If a gate you judge
necessary (a LAN journey, a device or a browser profile) cannot be run, say so in
the PR and in your report. Do not present PR creation or merge as proof that an
untested feature works.

## Public commit review unavailable

The local public-commit guard has a reviewer check every staged commit: Codex
first, then Claude when Codex cannot give a verdict. The order, models, and any
operator-specific block policy come from the untracked local configuration in
`$(git rev-parse --git-common-dir)/hooks/nebula-public-commit-review.json`
(`reviewers`, `policy_file`); keep that configuration and the policy text out of
the repository. On the Core host where Butler commits, the configuration names
a `command` reviewer that reviews on Butler's configured harness profiles
through Core (see "Public commit review" in
`docs/design/butler-supervisor-powers.md`). A reviewer that returns `block` or `uncertain` is final; the
next reviewer runs only when the previous one could not start, timed out,
failed, or returned an incomplete result. Each passed or bypassed review is
recorded in `nebula-public-commit-reviews.jsonl` beside the hooks directory.

The guard skips 2 KiB parts that already appear in the public HEAD text, then
packs the remaining parts into review calls of up to `batch_chars` (default
24 KiB). It runs the first call alone and then up to `parallel_reviews` calls
at once (default 4). A `codex` reviewer can also set `reasoning_effort` (Codex's
default when omitted) and `codex_home`, an absolute Codex login folder such as a
second signed-in account (`CODEX_HOME`). Reinstall with
`python3 scripts/install_public_commit_guard.py --upgrade` after the guard changes.

The operator gives standing approval to bypass the guard when **every**
configured reviewer is unavailable: the guard reports `No configured reviewer
was available`, and a trivial `codex exec` and `claude -p` confirm a usage
limit, an authentication failure, or an outage. Retry once first. Never bypass
a commit that any reviewer reviewed and did not allow, and never bypass to
commit secrets or research material the guard exists to keep out of the public
repository.

Use only the guard's tree-scoped bypass, for one commit at a time:

```sh
TREE=$(git write-tree)
REASON="Public review unavailable: <cause, e.g. Codex and Claude usage limits until 2026-11-21>"
NEBULA_PUBLIC_COMMIT_BYPASS_TREE=$TREE \
NEBULA_PUBLIC_COMMIT_BYPASS_REASON="$REASON" \
git commit -F <message file ending with "Public-Review-Bypass: $REASON">
```

The reason must be 10-200 printable characters on one line and match the
`Public-Review-Bypass:` trailer exactly. Set the variables only on that command,
never in a shell profile or session environment. Name the bypass and its cause in
the pull request description. Do not create guard bypass marker files or edit the
hooks.

## Core deployment artifact cleanup

Deployments keep no rollback releases or rollback snapshots. The simulation
deployer in `scripts/simulation/nebula_deployer.py` deletes its candidate
checkout after every `prepare`, and after every `promote` or `rollback` it
deletes each release, Core-retained release (`state/v3/runtime/releases`),
snapshot and temporary file that the running Core does not use. It keeps the
foreground release, every version deployment status reports (API, target,
resident, worker and project versions), the pending candidate and an unfinished
deployment's target and starting release, and never deletes a path a running
process uses. An unreadable deployment status keeps every release. The
selection lives in `scripts/simulation/nebula_deploy_cleanup.py`; each run's
removed paths and sizes are in `artifact_cleanup` (result and deployer state)
and in `deployment-records/artifact-cleanup-*.json`.

Deployment backups are operator opt-in: `--backup` on `promote` or `cycle`
takes a coherent snapshot before a legacy release switch, or an online
PostgreSQL dump before a supervisor-mode promotion. Never add `--backup` unless
the operator asked for it. That run keeps its backup; the next promotion
removes it. Supervisor-mode rolling promotion and code rollback preserve live
data and never restore a snapshot. During an unverified legacy cutover every
snapshot is kept until recovery is verified.

`prune-artifacts` lists what earlier deployments left (a dry run);
`prune-artifacts --delete` removes it under the same checks. Run the delete
on the live host only when the operator asks. A cleanup failure is reported
separately; it never rolls back a healthy Core.
