# Local test selection for agents

Nebula has no CI test workflows and no committed test-selection receipt. Tests run
locally at the discretion of the agent or human who makes the change.

Nebula is an agile environment: run the thinnest tests that prove the change, and
nothing wider.

- **Changed one file: never run the full suite.** Run only the test files that
  exercise that file. Find them by searching the tests for the changed names; do
  not use directory globs such as `tests/v3/test_butler_*.py`.
- **Changed one function: never run a whole test file.** Run the individual tests
  that exercise that function: `pytest path::test_name` or `-k`, `vitest -t`, and
  Playwright `--grep` with the exact test title.
- **New behaviour gets one focused test.** Write the smallest test that fails
  without the change and passes with it, and run that test, not its neighbours.
- **A browser or real-Core journey is one named test,** run only in the browser
  projects the change can affect. Never run whole spec files or every project, and
  add a real-Core or LAN check only when server-owned state or origin-sensitive
  behaviour changed.
- **Do not widen a run to investigate.** When a selected test fails, run that test
  again on unchanged `origin/main` to see whether it already failed, rather than
  running more suites.
- **No exploratory setups.** Don't build scratch Cores or ad hoc browser scripts
  when a committed focused test can prove the change. If one is genuinely
  needed, keep it to a single journey.

A general request such as "test it", "commit/PR/merge", "deploy" or "release" never
by itself calls for a wider run.

Before the merge, report in the PR description what you ran, the outcomes, and what
you chose not to run. Never present an untested workflow as verified. See
[the local test guide](../../docs/TEST_SELECTION.md) for commands, fixture journeys and
the local full-run guard.
