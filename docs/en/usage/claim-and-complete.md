# Claim, Workflow Gates, Completion & GC

[English](claim-and-complete.md) | [日本語](../../ja/usage/claim-and-complete.md)

Detailed reference for `orchestune agent claim`, `orchestune agent complete`, `orchestune agent workflow next`, `orchestune agent workflow check`, and `orchestune gc`. Back to [Usage & Command Reference](../usage.md).

---

## 1. Claiming a Task and Preparing a Worktree (`orchestune agent claim`)

To begin work on a provisioned subtask issue, use the `orchestune agent claim` command. It safely validates prerequisites (such as dependency completion), fetches the base branch, prepares an isolated task worktree, records the active state in the local ledger, and updates the task issue's status labels in a single atomic flow.

```bash
# Claim a task by specifying its issue number
orchestune agent claim --apply 123
```

The pre-claim fetch avoids updating `FETCH_HEAD`, but still needs write access to the Git metadata for refs and downloaded objects. If it fails, inspect the reported Git error; for permission or read-only errors, check the checkout and shared Git directory (`git rev-parse --git-dir --git-common-dir`). Retry the original claim command in an environment authorized to write the Git metadata. Worktree creation also requires Git metadata write access, so a standalone successful fetch does not guarantee the claim can complete.

Upon success, the command prints the issue number, claim ID, branch name, prepared worktree path, and base reference, and exits with code `0`. Navigate to the prepared worktree path (`cd <worktree_path>`) and start development.

### Major Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--apply` | disabled | Claim the task, prepare the worktree and update state. |
| `--next` | disabled | Automatically select and claim the next eligible `status:queued` task (for Pull workers). |
| `-p` / `--parent-issue <number>` | inferred from current `parent/issue-<N>` branch | Target parent EPIC issue number for `--next`. Cannot be combined with `--any-parent`. |
| `--any-parent` | disabled | Discover eligible child tasks across all open EPIC issues (requires `--next`; cannot be combined with `-p`). |
| `--parent-label <LABEL>` | none | Filter EPIC issues discovered by `--any-parent` (repeatable AND filter; requires `--any-parent`). |
| `--json` | disabled | Emit a single JSON object to stdout. |
| `--ttl <seconds>` | `14400` | Remote CAS lease TTL in seconds (positive integer). Short TTLs (e.g., `3600`) are recommended for ephemeral scheduled Web AI sessions. |
| `--resume <claim_id>` | none | Resumes an interrupted claim using its expected generation and verified local worktree. |
| `--adopt-pr <number>` | none | Claims a verified orphaned PR or a PR named by a duplicate-pr notice from `status:blocked-human-review`; cannot be combined with `--resume` or `--amend-footprint`. |
| `--amend-footprint` | disabled | Widens the held claim's file reservation. Cannot be combined with `--resume`. See below. |
| `--add-path <path>` | none | Path to add to the held claim's file reservation (repeatable; requires `--amend-footprint`). |
| `--state <path>` | `run_state.json` | Path to the run-state ledger file. |
| `--timeout <seconds>` | none | Timeout in seconds for acquiring the run-state lock. |

### Recovering an orphaned PR

When a worker exits without completing its claim, GC may report `completed_orphaned_pr`. To adopt the existing PR without requeueing the issue, run from the primary checkout:

```bash
orchestune agent claim <issue> --adopt-pr <pr>
orchestune agent claim --apply <issue> --adopt-pr <pr>
cd <reported-worktree>
./scripts/local-ci.sh
orchestune agent complete --apply --issue <issue> --pr <pr> --result done --reviewer <bot> --review-reply <file>
```

The claim requires the latest trusted notice to match the current PR number and HEAD, plus a unique open same-repository PR, canonical head branch, parent base, and matching remote HEAD. An `orphaned-pr` notice requires a unique receipt for the old execution and proof that it stopped. A `duplicate-pr` notice without a corresponding orphan receipt can proceed through the normal admission gates, including checks for conflicting claims and unfinished completions. If an orphan receipt remains, it receives the same strict validation and stop check as an `orphaned-pr` adoption. Before adopting a receiptless duplicate notice, an operator must confirm that the old execution has stopped and ownership is clear; the ledger cannot prove that no unrecorded execution is running. Missing or ambiguous evidence, another claim, an unfinished completion, a fork, or a changed HEAD causes rejection. The adopted PR number and HEAD are bound to the claim; a later HEAD change prevents completion. The normal local CI and review evidence gates still apply. Manual merging bypasses the Layer-1 gate.

Newer mismatched notices, untrusted authors, or markers that do not match the PR and HEAD cause adoption to be rejected.

### Failure Handling

If a claim cannot proceed due to unmet dependencies, conflicts, or environmental errors, the command exits with a non-zero exit code and outputs the failure reason along with recommended next actions to stderr. Follow the diagnostic instructions to resolve conflicts or resume an interrupted claim using `--resume`. If already working inside the claimed task worktree, running claim again is not needed.

When a claimed child task references a `parent/issue-<N>` base branch that does not yet exist, claim checks whether the parent is an EPIC issue and automatically creates `parent/issue-<N>` from `main` on origin before creating the worktree. If the parent issue is not an EPIC or branch creation fails, claim stops with `base_resolution_failed` without persisting reservations or altering labels. Furthermore, if `git worktree add` fails during a new claim and no worktree directory was created on disk, the initial reservation is discarded immediately so that the issue can be retried directly without requiring `--resume`.

When re-running `orchestune agent claim <N>` for an issue you already hold, it fails with `existing_claim_unrecovered` and prints the worktree path, the `--resume` command, and the `--amend-footprint` command as next actions.

When GitHub GraphQL is unavailable (for example, Claude Code cloud sessions answer it with HTTP 403, and older `gh` releases reject the `parent`/`blockedBy` fields), claim reads and updates the issue through the REST API (`gh api`) instead: issue body, state, labels, native parent and blocked-by dependencies, and the repository name. Dependencies are accepted only when the REST API reports their total and the listed dependencies match it; otherwise claim stops with `forge_unavailable` (exit code `35`) rather than treating the issue as having no dependencies. Other unexpected errors still report `generic_error` without details, plus the exception class as `error_type=`. `orchestune agent complete` likewise reads the pull request evidence (head, base, state, merge commit, changed files and CI checks) through REST. The REST API reports neither closing-issue references nor the review decision, so the review decision is not recorded. Completing with an already merged pull request instead checks the claimed Issue's timeline for proof that the merge closed it: a closing keyword in the pull request body (such as `Closes #N`, in the same-repository `#N` form) names the Issue, GitHub cross-referenced the pull request on the Issue, the merger closed the Issue right at the merge, and it was not reopened afterwards. Without that proof (for example a link made only in the sidebar, a pull request into a non-default branch, or an Issue closed by hand well after the merge) completion is rejected; complete where GitHub GraphQL is available. The REST `closed` event does not say what closed the Issue, so a manual close by the merger right at the merge cannot be told apart from the automatic one.

### Footprint overlap warnings

An interactive claim succeeds when its only conflict is a `footprint` overlap with another **interactive** reservation. The command then prints a `Warning:` to stderr with the other Issue number, branch, worktree, and the overlapping files (also in the preview). When you see it, agree on the merge order with the other task; whichever merges later resolves the conflicts when rebasing.

An interactive claim is still rejected with `claim_conflict` when:

- the overlapping reservation belongs to dispatch (an autonomous agent launched by the Dispatcher)
- either side is a repository reservation (`repository_reservation`)
- the overlapping reservation is `forced_serial`
- both write the same `shared_contract` (`shared_contract`)

A dispatch claim is rejected on any footprint overlap, whoever holds the other reservation.

### Widening the reservation (`--amend-footprint`)

If the task turns out to need files outside its held file reservation, run:

```bash
orchestune agent claim <N> --amend-footprint  # preview
orchestune agent claim --apply <N> --amend-footprint
# Or explicitly specify paths to add:
orchestune agent claim --apply <N> --amend-footprint --add-path path/to/file.py
```

The new footprint is the union of the held footprint, the Issue footprint, any paths specified via `--add-path`, and every file already changed in the worktree since the claim base (committed, uncommitted, and untracked). It never shrinks.

Both interactive tasks and locally executed dispatch tasks can use amend. For dispatch tasks, editing the Issue body by hand is not necessary: by specifying `--add-path`, amend automatically updates the Issue body footprint while preserving other fields. Furthermore, when `--timeout` is not specified for a dispatch task, the ledger lock acquisition timeout defaults to 600 seconds (compared to 0 seconds for interactive tasks).

The command re-checks conflicts against every other active reservation and, on conflict, changes nothing and reports the conflicting issue. A footprint overlap with an interactive reservation is reported as a warning, as for a new claim, and the reservation is still widened. If added paths overlap with an unclaimed `status:queued` task, a warning is printed to stderr. On success it updates the Issue footprint, posts a record marker comment (`<!-- orchestune:footprint-amend claim_id=<id> -->`) to the task Issue, and updates the ledger (duplicate comments are not posted on reruns with the same claim ID and added paths). The worktree, branch, claim ID, and labels stay unchanged. Only completed local file reservations in the claiming workspace (with its matching claim marker) are eligible. Switching to a repository reservation is not supported.

### Resuming and replacing review triggers

Resume the same round, reviewer and HEAD with `scripts/wait_for_review.py --pr <PR> --bot-name <bot> --round <n> --no-post`. This is read-only. A posting-mode resume also reuses the existing trigger, including a trigger missing its mention. Round 2+ validates the judgments already in the posted trigger; use `--body-file` when opening a new round or replacing a trigger.

To replace the current round after a HEAD change, specify its `--round <n>` in posting mode. A reviewer change additionally requires an explicit human instruction and `--switch-reviewer`. The replacement comment includes `<!-- orchestune:review-replaces trigger=<old-id> -->`; only a unique same-author chain is accepted. The script verifies the new comment before changing the old trigger marker to `superseded-trigger`, preserving the reply and round/head metadata. Replacements do not reset the five-round budget. A return to an ancestor's same reviewer/HEAD is refused because the executions cannot be distinguished.

If POST confirmation is unknown, re-fetch; never resend an unconfirmed request. If marker cleanup fails after verification, resume the verified trigger or use `--round <n> --repair-trigger-markers` to retry only the old-marker cleanup. This option cannot be combined with `--no-post` and never replaces a HEAD/reviewer. The durable local posting journal is under `.orchestune/ci/review-replacements/`.

MCP `--validate-request` returns `request_operation: replace`, the source trigger ID/reviewer/HEAD/author, the target HEAD/reviewer/round and one combined `trigger_body`. Replacement snapshots must preserve `user.login` on source and destination comments; missing source authors return Exit 30 before posting. The external client performs the same post/re-fetch/cleanup protocol; offline evaluation never POSTs or PATCHes. Unrelated duplicates, forks, missing sources and cross-author replacements stop processing. After replacement, timestamp-only results are insufficient: a result must bind explicitly to the requested commit; old-HEAD results remain history.

### Review wait timeouts and stalls

Every online wait is finite. Exit 20 means no result within `--timeout` (default 1800 s); Exit 21 means the current round's in-progress tracker (same round and requested HEAD) kept the same signature for `--stall-grace` (default 600 s). Any change to that tracker restarts the stall grace, never the overall timeout. A tracker from an earlier round or another HEAD is not a stall, so an unanswered trigger stays Exit 20. Both budgets use a monotonic clock, so wall-clock corrections neither shorten nor extend them. Sleeps never exceed the remaining budget; the wait can be overrun only by the poll already in flight (each `gh` call is limited to 30 s) and one final 30 s HEAD lookup. Exit 30 (Completed with no review content) and Exit 11 (single-snapshot evaluation) keep their own meanings.

With `--output-file`, Exit 20/21 replace the file with this run's diagnostic: `acquisition_status: unavailable`, `reason_code` (`review_timeout` / `review_stalled`), `exit_code`, repository, PR, reviewer, round, trigger ID and time, requested HEAD, a fresh `current_head_sha` (null when the lookup fails, never the requested HEAD) and `wait_diagnostics` (elapsed time, timeout and grace settings, the last current-round tracker's ID, status, update time and body SHA-256, and bot items observed since the trigger as provenance only). `reviewed_head_sha` and `review_target_sha` are null, so the record is never review evidence for `orchestune agent complete`. Sections are `complete` only when the last poll fetched them. If the file cannot be written, the command exits 2 and removes the old file instead of leaving an earlier success in place.

Recovery uses the same single waiting path:

1. Read the exit code, the diagnostic JSON and its trigger/HEAD.
2. Exit 20: resume once with `--no-post --round <n>` for the same reviewer; from Round 2 passing the round's `--body-file` is optional (the resume validates the already-posted table; if passed, it must match). A resume never posts or opens a round.
3. Exit 21: check the tracker's last progress and, when visible, the related workflow run/job. Codex's internal job is not visible: record it as unknown rather than assuming a GitHub Actions run exists. Then resume as in step 2.
4. Exit 30: re-fetch with `--no-post`; the tracker table is not a review result.
5. Change reviewers only when a human explicitly chooses it, with `--switch-reviewer` (verified replacement or the next round). Switching is not an automatic recovery default. If Claude does not start, check the workflow actor, `allowed_bots`, trigger marker and job conclusion instead of reposting.
6. If bounded resumes still fail, stop with `orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout` (or `review-stalled`). A timeout is never a pass or a skip.

Keep the wait to a single `wait_for_review.py` process. Never monitor a background wait with a polling loop or use `pgrep -f` / `pkill -f` (which self-matches the caller's command line and causes an infinite loop or terminates the shell). When a tool call yields, use the same session/task ID for continuation notifications rather than launching a new process. If tool execution limits can be configured, add margin beyond `--timeout` for polling (30 s per `gh` call) and the final HEAD lookup (30 s) to prevent abrupt termination. Resume with `--no-post --round <n>` only after confirming the original wait process has terminated; never rely on internal posting controls as authorization for concurrent wait processes.

### Participating Pull Workers (`orchestune agent claim --next` and `orchestune-worker`)

To participate as an execution worker from a separate machine, clone, interactive session, or scheduled Web AI (ephemeral VM), use `orchestune agent claim --next` to pull the next eligible task. This enables a Push / Pull hybrid workflow where a single owner runs the control/integration plane while task execution is distributed across multiple machines.

```bash
# Preview eligible candidates and skip reasons for a single EPIC without mutating state or leases
orchestune agent claim --next -p <parent_issue_number> --json

# Claim the next eligible task from a single EPIC, acquire its remote CAS lease, and prepare the worktree
orchestune agent claim --next -p <parent_issue_number> --apply --json

# Lightweight dry-run pre-check across all open EPICs (exits 23 immediately when no task is eligible)
orchestune agent claim --next --any-parent --json

# Filter EPICs by label and claim with a short TTL (3600s) for ephemeral scheduled sessions
orchestune agent claim --next --any-parent --parent-label <label> --apply --ttl 3600 --json
```

#### EPIC Board Auto-Discovery (`--any-parent` / `--parent-label`) & Dry-Run Pre-Check

- **`--any-parent` (requires `--next`; mutually exclusive with `-p`)**: Automatically discovers open `orchestune:epic` issues across the repository and selects the next eligible child task. Held EPICs (`status:blocked-human-review`, `status:external-lock`, `status:manual-merge-required`, `status:blocked`) and EPICs with open or unresolvable `blocked_by` dependencies are **excluded fail-closed**.
- **`--parent-label <LABEL>` (repeatable; requires `--any-parent`)**: Restricts discovered EPICs to those carrying all specified labels (AND filter).
- **Deterministic cross-EPIC ranking**: Ranks candidates by started parents first → parent EPIC priority (`high` > `medium` > `low`) → parent issue number → child priority → `risk: true` first → `created_at` → child issue number.
- **Work in progress** — Eligible EPICs with a `parent/issue-<N>` branch on `origin` come first. Local branches are used only when no `origin` is configured. A failed lookup stops selection. For a started EPIC, `selection_reason` includes `in_progress=true`.
- **Lightweight dry-run pre-check**: At the start of a scheduled run, execute `orchestune agent claim --next --any-parent --json` without `--apply`. If it exits with `23` (`NO_ELIGIBLE_TASK`), stop immediately without creating a worktree or doing further exploration.
- **Short TTL & expired lease recovery**: For ephemeral VM sessions, `--ttl 3600` (CLI default: `14400`s) is recommended. If a session disconnects or times out and its lease expires, GC on the control plane (`orchestune-dispatch --apply --integrate-only`) recovers it fail-closed: it requeues `status:in-progress` back to `status:queued` when no open PR exists, or transitions to `status:blocked-human-review` with `--adopt-pr` guidance when an unmerged open PR exists.

Key exit codes:

- `0`: Claim succeeded (`issue_number`, `parent_issue_number`, `claim_id`, `branch`, `worktree_path`, and `base_ref` are returned). Move into `worktree_path` to run implementation, CI, PR creation, and review, then run `orchestune agent complete --apply` to post the Outcome Record and release the remote lease.
- `23` (`NO_ELIGIBLE_TASK`): Normal exit when no task is currently eligible due to dependencies, 3-layer distributed Footprint conflicts, active remote leases, or no eligible EPICs (see `skips` in the JSON output).
- `24` (`REMOTE_LEASE_CONFLICT`): Safe stop when another worker won the remote CAS lease race (never mutate labels manually or force-delete leases).

The `skills/orchestune-worker/SKILL.md` skill provides a thin Pull-side wrapper for participating machines and pairs with running `orchestune-dispatch --apply --integrate-only -p <parent_issue_number>` (optionally with `--loop`) on the single control owner for integration and GC. See the [Operator Guide](../operator-guide.md) for the 3-step scheduled Web AI onboarding guide.

---

## 2. Local CI Evidence Storage and Task Completion (`orchestune agent complete`)

`orchestune agent complete` succeeds when it has posted the fixed Outcome Record, confirmed the corresponding Issue label (`status:done`, `status:blocked`, or `status:not-needed`), and durably saved the handoff and replay receipt in the shared ledger. Success does not mean the PR is merged, an independent not-needed review is approved, or the worktree is collected. `done` validates local CI, PR/head, child review evidence ([Dispatch & Integration §2.5](dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate)) and token-limit evidence before publication; GC consumes that evidence. Legacy completion paths still perform their own token-limit checks.

Run `orchestune agent complete --apply --issue <N> --pr <PR> --result done` from the claimed worktree; `blocked` requires `--reason`, and `not-needed` can also reserve an unclaimed Issue without creating a worktree. The command prints a completion ID before remote effects. To resume interrupted publication, repeat the same arguments with `--completion-id <ID>` using the matching claim marker, or the explicit completion ID for an unclaimed Issue. A changed request or owner/generation cannot overwrite the frozen request. After handoff, replay returns the stored result even if a later policy queued the Issue or GC removed the active entry; it does not restore old labels.

### Evidence Storage Location and Git State
- **Default Storage Location**: `.orchestune/ci/ci_evidence.json` inside each worktree.
- **Git Ignore**: `.orchestune/ci/` is registered in `.gitignore`, ensuring evidence and atomic temporary files (`.tmp.*`) never dirty the worktree's clean git status.
- **Environment Override**: Setting `ORCHESTUNE_CI_EVIDENCE_PATH` allows specifying a custom evidence file location.
- **Permission Isolation & Sandbox Support**: Even in restricted sandbox environments or linked worktrees where the Git metadata directory (`.git` or `.git/worktrees/<name>`) is read-only, evidence invalidation, recording, and verification succeed as long as the worktree itself is writable.
- **Migration Note**: Legacy evidence previously recorded under `.git` is not reused by the new default path. After migrating, rerun local CI (`./scripts/local-ci.sh` or `.\scripts\local-ci.ps1`) to record fresh evidence.

### Local CI Modes (fast / full) and 2-CPU VM Profile

`scripts/local-ci.sh` (Linux/macOS) and `scripts/local-ci.ps1` (Windows) support `--mode full|fast` (PowerShell: `-Mode full|fast`, or environment variable `ORCHESTUNE_LOCAL_CI_MODE`). The CLI flag takes precedence over the environment variable, and omitting both defaults to `full` (any value other than `full` or `fast` fails closed with exit code `2`).

- **`full` mode (default)**: Runs the full test suite (unit/integration tests with `--cov=orchestune --cov-branch --cov-fail-under=90` plus a `--no-cov` phase for heavy Quint, Hypothesis stateful, and `tests/e2e` suites), Quint toolchain verification, `detect_bloat.py`, and `gitleaks`, recording `ci_mode: "full"`, `coverage_enforced: true`, and `quint_executed: true` in `ci_evidence.json` (v2). Required when offline or when remote CI is disabled.
- **`fast` mode**: Runs deterministic change-impacted tests selected by `scripts/select_impacted_tests.py` plus contract-core tests under `--no-cov`, recording `ci_mode: "fast"`, `coverage_enforced: false`, and `selection_basis`. It automatically promotes to `full` mode when:
  - Any fallback-triggering file changes (`pyproject.toml`, `uv.lock`, `tests/conftest.py` and modules listed in its `pytest_plugins`, `tests/suite_collection_support.py`, `scripts/local-ci.sh`, `scripts/local-ci.ps1`, `.github/workflows/ci.yml`, `scripts/select_impacted_tests.py`, or unmapped files under `tests/fixtures/`), or `git diff` fails.
  - Quint verification runs conditionally via the domain-scoped mapping in `scripts/select_impacted_tests.py`: changes to `scripts/quint-check.*`, `package.json`, or `package-lock.json` select all registered Quint tests, while domain-specific changes (e.g., `orchestune/dag/`, `orchestune/dependencies/`, `orchestune/ledger/`, `orchestune/dispatch/loop.py`, `specs/quint/*.qnt`, `tests/test_quint*.py`, or `tests/*stateful*.py`) select only the corresponding domain's Quint tests.
- **Recommended 2-CPU VM profile (e.g. Antigravity VM)**:
  - `ORCHESTUNE_TEST_WORKERS=2`: Caps pytest-xdist workers to 2 to avoid oversubscription on 2-CPU hosts.
  - `ORCHESTUNE_SHARED_MYPY_CACHE=1`: Shares `<git-common-dir>/mypy_cache` across worktrees (enabled by default; set `ORCHESTUNE_SHARED_MYPY_CACHE=0` to opt out).
  - `ORCHESTUNE_LOCAL_CI_TIMING=1`: Emits per-phase `[local-ci-timing]` durations to stderr.
  - When `TMPDIR` is unset on Linux, `local-ci.sh` automatically probes executable `/dev/shm` for pytest temporary directories and cleans them up on exit.

---

## 3. Next workflow action (`orchestune agent workflow next`)

Use `next` with the task's explicit session directory to derive its earliest
unfinished stage and show the checks, safe suggested actions, references, and
expected artifacts. It reads the same workflow evidence as `check` and never
claims, fetches, runs CI, requests review, posts comments, changes labels, or
writes workflow state. JSON status controls the exit code; a suggested command
is display-only and is never run.

```bash
orchestune agent workflow next --issue 1497 --session-dir .orchestune/tmp/task-example --json
orchestune agent workflow next --issue 1497 --session-dir .orchestune/tmp/task-example --pr 42 --json
```

When using an explicit MCP snapshot, pass `--snapshot PATH`; it is also accepted
while plan context is absent so the Issue and claim can still be validated.

`next` returns `ready` when an action can be derived, `waiting_human` when a
human decision is required, `unmet` for missing or invalid evidence that blocks
a safe decision, and `terminal_blocked` only for a verified blocked Outcome.
During `prepare`, an absent session directory, plan, plan marker, or referenced
state file is ordinary missing work: `next` returns `ready` with creation guidance
in the `prepare` action and `context_recorded.missing`. `check` remains `unmet` and
reports the same guidance. Neither command creates files; malformed context stays
`unmet`.
Plain text from `next` also shows the target, stage, reason, next owner, progress condition, next action, and evidence in one guidance block. It projects the existing actions only, and an unresolved value is not shown as a command. `check` text and both JSON results omit this block.

A verified handoff returns `ready`, reason `handed_off`, and no actions. See the
[workflow evidence contract](../../plans/local-ci-workflow-enforcement.md) for the
stage and JSON schema details. In the `complete` stage, `terminal_receipt` can
be an `unmet` check inside an overall `ready` result: it represents the Outcome
receipt that the suggested `complete` action will create.

---

## 4. Read-only workflow gates (`orchestune agent workflow check`)

Inspect task evidence using an explicit session directory. These advisory checks
do not claim, fetch, run CI, request reviews, post replies, change labels or write
workflow state. Existing completion gates remain authoritative. A ready result
checks observable structure and bindings; it cannot judge the meaning or
completeness of an impact classification.

```bash
orchestune agent workflow check pre-claim --issue 1496 --session-dir .orchestune/tmp/task-example --json
orchestune agent workflow check pre-edit --issue 1496 --session-dir .orchestune/tmp/task-example --json
orchestune agent workflow check pre-pr --issue 1496 --session-dir .orchestune/tmp/task-example --pr-body .orchestune/tmp/task-example/pr-body.md --json
orchestune agent workflow check pre-complete --issue 1496 --session-dir .orchestune/tmp/task-example --pr 42 --review-reply .orchestune/tmp/task-example/review-reply.md --json
```

| Gate | Evidence |
|---|---|
| `pre-claim` | Current Issue Footprint YAML and resolved dependencies, mode/backend, reviewer provenance and applicable plan approval. |
| `pre-edit` | Matching Issue/state/ledger claim generation, repository/branch/worktree and reservation; immutable impact table and SHA256 digest. |
| `pre-pr` | Clean worktree, current HEAD/tree/CI-definition/lockfile/environment evidence, claim base and required PR sections. Supply `--pr-body PATH` before PR creation, or `--pr N` to inspect its description. |
| `pre-complete` | Current PR identity/base/head, existing completion and review validators, complete current-round judgments, review target SHA and exactly one required posted reply. |

The plan contains exactly one `orchestune-workflow` YAML fence with
`schema_version: 1` and `state: workflow-state.json`. State paths are relative to
the plan within the session; escaping paths and symlinks are rejected. See the
[state contract](../../plans/local-ci-workflow-enforcement.md#persisted-workflow-context-and-plan-marker)
for the executor-authored fields. The initial scope artifact contains only a
Markdown table with `Reference`, `Decision`, `Rationale` columns. Decisions are
`in scope` or `out of scope`, each with a nonempty rationale. Store discoveries
in a separate reconciliation instead of rewriting that initial artifact.

JSON schema v1 includes `issue_number`, `claim_id`, derived `stage_id`, requested
`gate_id`, `status`, `reason_codes`, `checks`, `actions`, `references`, `artifacts`
and `observed_head_sha`. Condition IDs come from packaged `stages.toml`. A later
gate includes earlier applicable stages; an earlier gate is rechecked against
current evidence. A known gate without an applicable owner is `unmet`.

| Exit | Status |
|---:|---|
| 0 | `ready` |
| 1 | Tool error: invalid packaged stages or an unexpected execution failure; no result JSON. |
| 2 | `unmet`: missing, invalid, stale, conflicting or unreadable evidence |
| 3 | `waiting_human`: required approval or reviewer selection is pending |
| 4 | `terminal_blocked`: verified blocked Outcome for the current generation |

Unknown checks aggregate to unmet; unmet evidence takes precedence over human
waits. Verified successful handoff returns ready without actions; conflicting
terminal receipts are unmet. `reviewer=skip` records skipped, never pass, and
retains the existing human integration gate. CI validation reuses completion's
current rules: base SHA is audit data; a base advancing alone does not invalidate
a tested HEAD. Tool errors return exit 1 without result JSON. Usage errors also
have no result JSON (exit 2); distinguish these from a valid unmet object.

For `backend=mcp`, pass `--snapshot PATH`; no GitHub CLI fallback is used. The
UTF-8 JSON object contains `snapshot_version: 1`, `repository: "owner/repo"`,
RFC3339 `observed_at`, explicit `claim_id` (null before claim), an `issue` using
`IssueRecord` fields, `dependency_issues` using the same format, and
`dependencies_complete: true`. With `--pr`, include a `pr` using `PrRecord` fields
and `review` using the existing
[review snapshot v1 contract](../../../orchestune/review/snapshot.py): repository/PR,
acquisition period, HEAD before/after, fully paginated issue comments, reviews,
inline comments and completeness declarations. Snapshots older than 300 seconds,
changed HEADs and conflicting identities are unmet. A JSON declaration is not
proof of collection completeness or permission. Deferred follow-up Issue
type/state requires independent evidence; an unverifiable snapshot cannot certify
it. Duplicate replies are diagnosed without repair or reposting.

---

## 5. Garbage Collecting Handoff-Ready Tasks (`orchestune gc`)

After `orchestune agent complete` records an Outcome and the related PR is merged, run the dedicated GC command from the primary checkout to release the reservation. It also supports interactive tasks that have no parent Issue.

Merge the PR from the primary checkout with the following command (it creates a merge commit and deletes the branch).

```bash
gh pr merge <PR> --merge --delete-branch
```

Depending on the environment, this command also removes the worktree. If it does, `orchestune gc` reports the worktree as `absent` and still releases the reservation.

```bash
orchestune gc  # inspect decisions without changes
orchestune gc --apply             # apply the decisions
```

Both the Dispatcher and `orchestune gc` discover verified completion journals and pending downstream policies independently of the Issue's `status:in-progress` label. Only matching label-confirmed handoff and replay receipt evidence allows new-format processing. Pending publication, inconsistent or unavailable evidence, and unverified legacy handoffs are retained. Legacy tasks without completion reservations keep their existing PR/cloud/Outcome detection paths.

The standalone command physically collects interactive worktrees; the Dispatcher collects dispatch worktrees through the same guarded collector. `done` requires the exact Outcome comment, a merged PR with matching head/base, reachable merge commit, worktree head and ownership. Clean `blocked`/`not-needed` worktrees are removed; dirty ones are retained without done history or a GC CompletionReceipt. Worktree-free reservations are policy subjects and are never passed to worktree removal.

Replay receipts and downstream context remain after active removal. Each policy uses a stable `(repository, generation, completion_id, policy_kind)` operation ID, saved with its decision and retry count before effects. Labels and close are reconciled against live state; comments use operation markers. Review-timeout retries retain pending/count/backoff state, and base-branch-red preserves attempt/marker/escalation behavior. Local not-needed subjects are closed; cloud and unclaimed subjects require independent review before close or dependency completion.

The default preview is read-only and creates no locks. Apply mode can update Issue labels, comments and close state, and launch independent reviews. Without a running Dispatcher, rerun `orchestune gc --apply` to advance pending policies; cloud reviews require `ORCHESTUNE_ROUTINE_ID` and `ORCHESTUNE_ROUTINE_TOKEN`. With no review provider or an unknown launch result, the review remains pending. A saved launch/attempt ID is reconciled when the provider supports lookup; unknown launches are never started twice. Unresolved launches escalate to human review after the configured review timeout; the policy and dependency remain pending. Review verdict comments carry the exact policy operation marker; generic labels alone do not approve a generation.

An interactive claim whose Issue or PR is already `CLOSED`/`MERGED` (for example, when `orchestune agent complete` never ran after an override merge) is released by both the Dispatcher GC phase and `orchestune gc --apply`, so it no longer blocks later claims with `footprint_overlap`. A claim is released only when it is interactive, no completion journal, stage or reservation owns it, the live Forge state is closed, and the same checks as `orchestune recover` pass (repository identity, marker generation, launch phase, no live process). The release removes the active entry and records a `release` recovery receipt with reason `closed-target:<CLOSED|MERGED>`; the worktree, branch and claim marker are retained, so remove them yourself after checking for uncommitted work. Preview shows `would_release` with reason `closed_target`. An open target is left alone, and a Forge error is held.

In addition to releasing ledger entries, standalone `orchestune gc` sweeps orphaned Orchestune worktrees (non-primary, under `worktree_root` or carrying a claim marker / managed branch, unregistered in `active_worktrees`, and backed by a `CLOSED` Issue or `MERGED` PR) and prunes missing worktree metadata, then removes managed local branches (`task/issue-*`, `claude/issue-*`, `parent/issue-*`, `integration/temp-parent-issue-*`) whose target is closed or merged. Branches with unmerged commits (not an ancestor of the default/parent branch and not matching a merged PR `head_sha`), branches checked out in a remaining worktree, `parent/issue-*` branches referenced as `base_branch` by an active claim, dirty/locked/current worktrees, `.holds/` records, and any target whose Forge or Git state cannot be verified are always held (never force-deleted). Human-created branches (such as `feat/*` or `fix/*`) and `integration/semantic-fix/*` are never touched. When local cleanup items exist, CLI output appends a dedicated `Local cleanup` section; otherwise existing output is unchanged.

All writers using the same resolved state path share its reentrant ledger lock across bounded remote operations and durable saves; physical removal also holds the per-worktree claim lock. Different state paths do not share that exclusion boundary. Running/current worktrees and ownership mismatches remain protected. If GC reports `current_worktree`, rerun from the primary checkout. Old `handed_off_to_gc` records are held for explicit evidence migration rather than automatically promoted; resume a recoverable publication through `complete` with its original completion ID and matching claim marker.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--apply` | disabled | Apply decisions and advance completion policies. |
| `--state <path>` | primary checkout's `run_state.json` | Select the ledger path. Relative paths are based on the primary checkout. |
| `--timeout <seconds>` | `0` | Lock wait time for the ledger and claim lock. Negative and non-finite values are argument errors. |
