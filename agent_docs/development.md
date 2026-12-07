# Development Agent Instructions

Read this file for implementation, testing, build, or commit work.

## Development Commands

Use `workflow_status(...)` to get a compact repository-health receipt and check
plan for the current task. Startup context is persisted locally, so repeated
status calls report changes without repeating routing and command details. Use
`run_checks(area=..., level="focused")` for focused validation and
`run_checks(level="precommit")` before every commit.

The managed pre-commit check runs three ordered stages. A fast static gate checks
metadata, minimum constraints, documentation, compileall, Ruff, and mypy. The
coverage stage is the canonical Python 3.14 test run and enforces 90% branch
coverage, plus the stricter committed statement and branch ratchets in
`release_routines/coverage_targets.json`. Artifact smoke tests run next on Python
3.14. Static tooling retains its pinned Python 3.11 runtime. The full Python
3.10 through 3.14 compatibility matrix and Python 3.10 minimum-dependency environment
run after dev merges and during release validation, outside the dev merge gate. The matrix
also runs offline DataLens conformance on Python 3.10 with SDK 3.1.0 and 3.2.0.
The post-merge Python matrix comes from `release_routines/python_support.json`;
its drift check fails when CPython releases or extra support make the window
stale, and reports `WAITING FOR UPSTREAM SUPPORT` without failing while core
dependencies cannot install on a newer minor. See `docs/PYTHON_SUPPORT.md` before
changing supported Python versions.
The matrix defaults to three parallel tox workers; set `PRECOMMIT_PARALLELISM` to a
positive integer to tune local resource use. The minimum environment must also
pass `pip check`. Runtime validation, package metadata, and static syntax targets all start at
Python 3.10. The permanent support floor also caps the rolling seven/eight-minor window.

Each successful managed stage writes a private receipt below `.rag_index/`.
Interrupted or failed runs may reuse a stage for 24 hours only when the working
tree, stage command, toolchain versions, and parallelism are identical. Reports
distinguish executed, reused, and failed stages. Any tracked-tree or toolchain
change invalidates the affected receipt. Do not commit unless every stage
passes or has a current exact-match receipt; if an interpreter or dependency is
missing, install it or explicitly report the blocker instead of skipping that
stage. Validation keeps the source and toolchain identity observed at the start
of the run. A change detected at a stage boundary or before final certification
invalidates the run; preserve the edits and rerun on the resulting tree, including
managed coverage target updates. Earlier receipts retain their original identity.
Legacy receipts are not reused, and commit readiness rechecks the toolchain.

The artifact gate copies the project into a temporary source tree outside the
checkout, builds one wheel and one sdist, validates their metadata and wheel
contents, and installs each artifact into its own temporary environment. It
imports every public module and exercises CLI help and the SQL support matrix
from the installed package. Fresh environments share the repository-local
`.tox/pip-cache` download cache to avoid unnecessary network work.

Strict Ruff, Ruff format, and mypy checks run over their complete configured
targets. Existing findings are tracked in a committed per-file and per-rule
baseline; every new finding or count increase fails, while debt removal passes
and is reported. Do not refresh the baseline to make a feature change pass.
Baseline updates are reserved for deliberate tooling upgrades or reviewed debt
cleanup and use the explicit
`python -m release_routines.lib.quality_debt lint --write-baseline` and
`python -m release_routines.lib.quality_debt type --write-baseline` workflows.

Do not run tests against external, shared, or production databases. Unit tests
must use fake connections, monkeypatching, and the autouse env fixture in
`tests/conftest.py`. Disposable Greenplum, Trino, and ClickHouse integration
tests are allowed only through `run_checks(area="sql", level="integration")`;
that workflow owns endpoint validation, temporary configuration, diagnostics,
and container/network/volume teardown. The `all` profile is exhaustive and
includes destructive fault groups and resource-intensive stress scenarios;
the GitHub agent queues advisory validation for final admitted PR heads.
Fault and stress profiles run as part of exhaustive candidate or manual validation. On x86_64, a skipped core/auth manifest
scenario is a failure.

Do not invoke local SQL integration as a normal implementation-completion step,
including when an integration scenario was added or changed. Run it only when
the user explicitly requests local integration validation or during release
readiness. Normal local work ends with focused and pre-commit validation, followed
by verified signed PR publication and durable handoff to the Pi.

## Test Layout

The root test fixtures remove the host's `NO_COLOR` preference so headless
theme-color assertions remain deterministic. Tests of monochrome rendering set
`NO_COLOR` explicitly with `monkeypatch`; the application continues to honor it.

Tests use a module-first tree under `tests/`, mirroring production package paths
before adding function or behavior directories for larger areas. Pytest collects
all Python filenames in that tree, so test modules omit the redundant `test_`
prefix while test functions keep the standard `test_*` names. Filenames must not
repeat ancestor areas such as `sql` or `ab_utils`, and catch-all names such as
`edges`, `improvements`, `coverage`, and `round2` must be distributed to the
subsystem they exercise.

Prefer cohesive test modules below 500 lines; no Python file under `tests/` may
exceed 700 lines. Put reusable fakes, factories, path helpers, and other
non-collected support in the nearest `_support` package. Keep global fixtures in
`tests/conftest.py`, scope area fixtures to the nearest area `conftest.py`, and
derive repository paths through `tests._support.paths.REPO_ROOT` rather than
counting parents from an individual test file.

For behavior tests, enter through the public facade and fake external or domain
operation boundaries. Keep patch locations in domain `_support` helpers so
internal moves need one support update. Focused algorithm tests and exported
underscore compatibility tests may retain private imports. In refactor-only
work, explain changed behavior expectations by naming the contract that changed.
Use Events/Barriers for real-worker ordering and fake clocks for elapsed-time
logic; keep waits bounded and release workers in `finally`. Architecture checks
should inspect Python syntax/imports rather than source spelling. Preserve exact
SQL safety, statistics, formatting and security contracts. The patterns and
reviewed real-timer exceptions are documented in `tests/_support/README.md` and
`tests/_support/stability.md`; repository tests prevent new scheduling sleeps
and direct source-spelling inspection.

Do not wait for, poll, or extend a turn for advisory integration completion
before finishing a normal commit. During the push watch, poll required checks
only; report an advisory integration status or URL only if returned incidentally
by that watch. Follow the authoritative advisory policy in `AGENTS.md`: do not
query advisory jobs, download logs or artifacts, diagnose, retry, or repair
them, even while required checks run. Explicit user investigation scope or
release readiness is required. Record known advisory failures as deferred
follow-ups using existing evidence; they do not expand the current task.
Every correction derived from an
integration failure must include a fast non-integration regression test using
fakes, configuration inspection, or a bounded simulation of the failure mode.

## Fresh-Agent Sequence

For a follow-up under an ongoing objective, carry the exact existing parent
objective and its authenticated source reference in the task context before
publication. Generic repair wording alone does not establish scope. Restore
available authenticated evidence rather than asking the owner to repeat an
already recorded objective; preserve the immutable starting prompt, original
signed context and chronological corrections. Keep source provenance outside the
v1 task-context fields, retain the prior-head digest for publication verification,
and bind the restored context to a fresh correction head, which the Pi admits
through the fraud check and green fast CI.
Restoring context does not transfer owner approval from the source PR.

1. Launch bare `codex` or bare `claude` from the canonical repository. Either
   launcher prepares a separate clone on refreshed dev before entering native
   Plan mode; both runtimes are generated from `agent_tools/agent_runtimes.py`.
2. Call `prepare_start(...)` for role-aware context and read its routed files.
   Pass the exact starting message as `user_prompt`; append subsequent user
   task corrections with `task_context(action="append", user_prompt=...)`.
   Planning and feature resume do not switch or pull branches.
3. Plan the task. After leaving Plan mode, call `git_workflow(action="start")`.
   Revalidate against any incoming dev changes; acknowledge a revalidation
   receipt with `sha=<after-sha>` after approving material plan revisions.
4. Run `change_impact(...)` and `workflow_status(...)`, then implement on the
   session-owned feature branch.
5. Run focused checks and `version_bump(...)` (creates a unique fragment).
6. Run mandatory `run_checks(level="precommit")`, then workflow status.
7. Commit explicit paths with `git_workflow(action="commit", ...)`. Before any
   publication, fresh independent read-only local reviewers use the session's
   CLI (`ATK_LOCAL_REVIEWER=codex|claude` overrides it; the receipt records
   `reviewer_runtime`). Every task uses frozen-candidate discovery batches with
   parallel scoped review cycles. The author assigns bounded component chunks
   and bounded cross-component integration checks in a frozen coverage plan.
   Validate exhaustive coverage of the immutable inventory and its interactions;
   every candidate item and required interaction needs an assignment. Each
   fresh isolated reviewer uses the selected CLI with high reasoning and
   enforced read-only access, completes its assigned scope and interacting
   context, and reports ALL novel current issues. Record bounded worker
   concurrency, scope and resource budgets in the plan instead of sending the
   whole candidate to every reviewer.
   Collect ALL active-cycle results. Retire each component or integration scope
   immediately after its completed result reports zero new issues. Keep it
   retired for the same frozen candidate and assignment, even when another
   scope finds issues. Later cycles run only scopes whose latest result found
   new issues, failed, was incomplete or remains missing. Failed, incomplete,
   tool-failed or uncertain results cannot retire scopes. One clean chunk is
   never aggregate approval.
   Bind the coverage plan and every result to all six subject fields:
   `repository`, `head`, `base`, `tree`, `task_digest` and `producer_id`. Resume
   interrupted cycles and reuse retired-scope proof only while every subject
   field and the plan binding match. Keep the original signed result and
   reviewer identity; reuse does not create a fresh review. An explicit
   non-approving, procedure-only migration may reuse completed zero-new-issue
   reports for the unchanged head, tree, dev base and assignments only
   after validating original signed bindings and exhaustive coverage. Record
   the transition to the current subject and plan; migration itself cannot
   approve source or publication.
   Later cycles exclude only OPEN issues in the current frozen batch, including
   rewordings. Do not fix code or retest during discovery. Discovery closes
   when ALL component and integration scopes have retired; unresolved issues
   still block approval. Only then fix ALL current-batch OPEN issues as one
   batch, run focused and mandatory checks, and start every scope's first pass
   on the changed candidate with EMPTY findings history. Do not send repaired
   findings/fix summaries or request prior-fix verification. A still-broken old
   issue rediscovered there is a new finding, not an exclusion. The append-only
   audit and durable task journal stay private. Changes to any subject field
   or the plan binding invalidate scope clearances and resume eligibility
   unless an explicit non-approving migration validates their reuse. A changed
   head, tree or dev base always resets ALL scope clearances and starts empty
   finding history. Unchanged head/tree/base retains current OPEN exclusions
   across replanning and task-only policy corrections; neither change clears
   the known blockers.
   Final aggregate approval needs one complete clean signed result for EVERY
   component and integration scope on the exact current subject and plan, no
   OPEN issues, and all approval gates. Retired-scope results count through
   their validated original proof. There is no minimum cycle count, second
   clean pass or retry cap. Initial feature validation and commit guards remain
   mandatory; diagnostic discovery of immutable committed HEAD with dirty
   procedure work can never produce approval. Final approval still needs a
   clean candidate and current exact checks/task binding.
   Reviewers receive only the current task/specification, assigned scope and
   purpose, plan/inventory digests and interacting context, current checks and
   original image evidence, plus current-batch OPEN exclusions in later cycles.
   Never forward historical author NAV or repaired finding history; retain it
   internally without using it as review guidance. This signed aggregate local
   review is the only source review the PR ever receives. Review and `refresh`
   advance the recorded dev base to the newest merged `origin/dev` commit
   contained in HEAD (with a revalidation receipt), and SQL Explorer changes
   automatically attach the
   current completed visual-review receipt. An explicit recorded user decision
   may instead require final aggregate source approval before visual checks,
   using the task-bound sequencing evidence described in
   [the agent workflow guide](../agent_tools/README.md). In that mode commit and
   source review proceed first, but publication remains blocked until a fresh
   complete visual receipt passes. Visual completion alone does not change the
   reviewed source or invalidate its approval.
8. Publication verifies the signed head and task attachment, archives the task,
   and hands ownership to the Pi. Finish with the PR link without waiting for
   review, approval, CI or merge. Never edit a handed-off branch.
9. The orchestrator verifies the signed local review receipt against the exact
   head and admits the PR (`agent-review` success); an uncovered head gets
   `action_required` and waits for a new local receipt. Its GitHub coding role
   only resolves conflicts. Separate Pi fix agents own pre-merge CI, post-merge
   compatibility and integration failures; they decide fixes themselves and never
   ask the owner planning questions. The only pauses are genuine credential,
   authentication or subscription problems, missing original plan or image
   evidence, and existing owner holds or vetoes. Only commits signed by the Pi
   controller key count as Pi fixes. Pi fix heads are admitted only after a narrow
   read-only fraud check (no deleted, skipped or weakened tests, no relaxed CI,
   baselines, coverage or checks configuration); a rejection queues a Pi
   correction. Merge needs that admission plus green fast-checks on the exact head;
   protected paths additionally need the owner's exact-head Telegram approval,
   requested only after fast-checks is green. Published work never returns to its
   developing machine. Diagnostic accounting and retained evidence survive
   retries, changed heads, partial repairs and restarts; no new retry limit
   applies. Established repair controls and holds remain in force.
10. Handoff refreshes clean dev. Recover interrupted publication with `push`,
    interrupted handoff with `handoff`, and pending dev refresh with `sync`.
    Dirty shared work is preserved and reported. Optional `feedback --pr <number>`
    is read-only and never transfers ownership back to a local agent.
11. Reenter native Plan mode before another feature; its fragment and task ID are
    distinct even while previous PRs are open.

The GitHub integration-repair role is explicitly authorized to monitor and fix
advisory integration after merge. Each repair should add fast regression coverage
and is gated by the fraud check and fast CI. Integration never gates a dev feature
merge.
Bootstrap-only legacy pushes retain the exact-SHA required-check watch.

Default direct `docs(...)` calls to `top_k=3`, avoid parallel broad reads, and
inspect cited line ranges with narrow `rg` queries. On failure, act on the
structured blocker before requesting diagnostic detail or reading `log_ref`.
An unchanged failure receipt means the tree should change before retry. Use
`workflow_metrics(...)` for response-cost analysis; its token count is a
serialized-byte estimate, not model billing telemetry.

For legacy bootstrap/release workflows only, if a watch is interrupted, resume it with
`git_workflow(action="checks", sha="<exact-pushed-sha>")` or
`agent_tools/mcp_tool.sh git-workflow checks --sha <exact-pushed-sha>`.
Never use the newest run on `dev` as a proxy for that SHA. Missing authentication,
API access, required workflows, or a bounded watcher timeout is a blocker.
