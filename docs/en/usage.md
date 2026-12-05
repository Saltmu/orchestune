# Usage & Command Reference

[English](usage.md) | [日本語](../ja/usage.md)

> **Documentation Layers**: [Quickstart](quickstart.md) (try in 5 minutes) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | **Reference** ([Setup Guide](setup.md) / **Usage & Command Reference (you are here)**)

## Preview and apply quick reference

The behavior of a command run with no extra option, and the option that switches between preview and apply, differ by command. Check this table before running one.

| Command | With no option | Switching option |
| :--- | :--- | :--- |
| `orchestune claim` | Preview | `--apply` to apply |
| `orchestune complete` | Preview | `--apply` to apply |
| `orchestune gc` | Preview | `--apply` to apply |
| `orchestune provision` | Preview | `--apply` to apply |
| `orchestune dispatch` | Preview | `--apply` to apply |
| `orchestune skills install` | Applies | `--dry-run` to preview |
| `orchestune skills update` | Applies | `--dry-run` to preview |
| `orchestune skills uninstall` | Applies | `--dry-run` to preview |
| `orchestune replan` | Preview | `--apply` to apply (`--confirm-preview <token>` is also required) |
| `orchestune remediate` | Preview | `--apply` to apply (`--confirm-preview <token>` is also required) |
| `orchestune recover` | Preview | `--apply` to apply |
| `orchestune maintenance compact` | Preview | `--apply` to apply |
| `orchestune maintenance prune` | Preview | `--apply` to apply |
| `orchestune review retry` | Preview | `--apply` to apply |
| `orchestune review override` | Preview | `--apply` to apply |

- A preview shows the result without changing Git refs, GitHub, or the ledger. Dispatch preview also saves local results and creates a report directory and lock (section 4).
- The `orchestune-dispatch` command takes the same options as `orchestune dispatch`.
- Only `skills` uses `--dry-run`. The commands that preview by default use `--apply` to make changes.
- A command not in this table has no option that switches between preview and apply.

Add `--apply` to mutating calls in existing Actions workflows and scripts. Remove the former `--no-apply` flag from preview calls. You can remove the legacy TOML `apply` key. The CLI flag determines whether to apply.

## Daily development flow

The flow for one Issue. For command details see section 7 (`claim`), section 8 (`complete`), and section 9 (`gc`).

```bash
orchestune claim <N>   # validate before starting (optional)
orchestune claim --apply <N>              # start and create the worktree
# implement, run local CI, open the PR and handle review in the worktree
orchestune complete --apply --issue <N> --pr <PR> --result done --reviewer <claude|codex|skip> --review-reply <session-dir>/review-reply.md
gh pr merge <PR> --merge --delete-branch   # merge from the primary checkout
orchestune gc          # inspect which reservations are released
orchestune gc --apply                     # release the reservations
```

## Next workflow action (`orchestune workflow next`)

Use `next` with the task's explicit session directory to derive its earliest
unfinished stage and show the checks, safe suggested actions, references, and
expected artifacts. It reads the same workflow evidence as `check` and never
claims, fetches, runs CI, requests review, posts comments, changes labels, or
writes workflow state. JSON status controls the exit code; a suggested command
is display-only and is never run.

```bash
orchestune workflow next --issue 1497 --session-dir .orchestune/tmp/task-example --json
orchestune workflow next --issue 1497 --session-dir .orchestune/tmp/task-example --pr 42 --json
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
[workflow evidence contract](../plans/local-ci-workflow-enforcement.md) for the
stage and JSON schema details. In the `complete` stage, `terminal_receipt` can
be an `unmet` check inside an overall `ready` result: it represents the Outcome
receipt that the suggested `complete` action will create.

## Read-only workflow gates (`orchestune workflow check`)

Inspect task evidence using an explicit session directory. These advisory checks
do not claim, fetch, run CI, request reviews, post replies, change labels or write
workflow state. Existing completion gates remain authoritative. A ready result
checks observable structure and bindings; it cannot judge the meaning or
completeness of an impact classification.

```bash
orchestune workflow check pre-claim --issue 1496 --session-dir .orchestune/tmp/task-example --json
orchestune workflow check pre-edit --issue 1496 --session-dir .orchestune/tmp/task-example --json
orchestune workflow check pre-pr --issue 1496 --session-dir .orchestune/tmp/task-example --pr-body .orchestune/tmp/task-example/pr-body.md --json
orchestune workflow check pre-complete --issue 1496 --session-dir .orchestune/tmp/task-example --pr 42 --review-reply .orchestune/tmp/task-example/review-reply.md --json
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
[state contract](../plans/local-ci-workflow-enforcement.md#persisted-workflow-context-and-plan-marker)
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
[review snapshot v1 contract](../../orchestune/review/snapshot.py): repository/PR,
acquisition period, HEAD before/after, fully paginated issue comments, reviews,
inline comments and completeness declarations. Snapshots older than 300 seconds,
changed HEADs and conflicting identities are unmet. A JSON declaration is not
proof of collection completeness or permission. Deferred follow-up Issue
type/state requires independent evidence; an unverifiable snapshot cannot certify
it. Duplicate replies are diagnosed without repair or reposting.

## Add parent-scope repair tasks with remediate

`remediate` adds review follow-ups and integration bugs needed to complete an existing EPIC.
It preserves completed and active children. Use `replan` to replace an unstarted decomposition generation;
handle new requirements by editing the parent or opening a separate EPIC.

Create a Markdown spec with YAML frontmatter. Omit `issue_number` to create an Issue, or set it to register an existing follow-up or bug.
Use `review-followup` or `integration-bug` for `kind`. Each `parent_acceptance` must match a parent checklist item or an existing subtask's acceptance criterion.
Origins must resolve to this parent's children, parent-branch PRs, or their comments.

```yaml
---
parent_issue_number: 693
subtasks:
  - id: repair-validation
    description: Repair validation found in integration review
    kind: review-followup
    # issue_number: 806  # Register an existing follow-up or integration bug
    footprint: [src/validation.py]
    depends_on: [existing-subtask-id]
    parent_acceptance: [Exact parent acceptance text]
    origins: ['#805']
    reason: Required to complete the parent validation requirement
---
```

```bash
orchestune remediate --spec remediation.md
orchestune remediate --spec remediation.md --apply --confirm-preview <displayed-token>
```

Inspect the evidence, Footprint changes, and dependencies in preview. Existing titles and text outside the Footprint are preserved, with repair evidence appended.
Follow-ups from #1277, including a depends_on-only Footprint or a `blocked-by #N` body reference, can be registered by supplying complete metadata and resolvable dependencies in the spec.
Created numbers are written back to the spec. Apply appends parent plan entries, marks an open final PR pending, and posts one parent audit per revision.
It does not start Dispatcher; the next `orchestune dispatch -p 693 --apply` cycle evaluates dependencies and conflicts.

Exit 3 means a stale confirmation token, with no writes. Exit 4 means partial registration or concurrent changes.
Keep the children, preview the same spec again, inspect `resume` and its remaining stages, then apply with the new token.
If a registered child's Footprint or other task metadata has changed, registration stops for manual review and preserves the running claim and edited metadata.
If number writeback failed immediately after creation, parent metadata and subtask_id identify the existing child.
A Forge without parent-metadata search may not rediscover a child interrupted before native linking. Check created Issues and put the existing number in the spec to avoid duplicates.
Exit 5 means all tasks are registered; 6 rejects parent/existing Issue state; 7 requires scope review; 2 means invalid input.
A closed parent or an already merged current parent branch is never implicitly reopened.

Apply re-fetches the parent immediately before writing, checks the plan block fingerprint, preserves text outside that block including Human Notes, and verifies readback.
GitHub's Issue body API has no compare-and-swap: a race between the final check and write cannot be fully prevented.
Serialize registration, provision, replan, and manual body edits for the same parent. Issue text passes through the existing Forge model's newline normalization.

### Cloud launch recovery

Ordinary `cloud-routine` and `codex-cloud` worker launches persist an
`orchestune:launch-attempt` JSON block in the task Issue before dispatch.
The journal is independent of the parent Issue's quota timestamps:

| Phase at interruption | Recovery |
|---|---|
| No journal | No provider call was authorized; start a new attempt. |
| `prepared` | The provider has not been called; resume the same attempt ID. |
| `unknown` | The call may have succeeded. Look up the exact attempt if supported; otherwise hold for human review. Never replay it as a queued task. |
| `launched` | The handle is durable. Restore the same ID, phase, start time, branch and handle even without a PR or local state. |

The built-in cloud providers do not currently offer attempt-ID lookup or
idempotent launch through these adapters. Normal Routine worker POSTs therefore
run once, without transport retries. A failure after the provider boundary keeps
the worktree and quota reservation. Local workers and Semantic Review's
`fire_text` retry contract are unchanged.

An unresolved attempt transitions to `status:blocked-human-review` with its ID
and reason. Changing the label to queued, losing local state, or waiting for the
quota window to expire does not authorize a replacement execution. Stop the
dispatcher and verify the old execution in the provider before intervening:
restore a verified handle with phase `launched` to resume it, or, only after
confirming no execution is running, archive/remove that journal block to permit
a new attempt. Never change `unknown` back to `prepared` by assumption.
This also applies when a reclaimed cloud task is intentionally retried.

The journal uses the existing single-dispatcher lock and Issue body API, not a
cross-runner compare-and-swap. Do not run independent dispatchers against the
same task concurrently. Pre-existing executions without journals retain the
legacy PR-based recovery behavior; missing historical handles cannot be inferred.

This document describes how to use the Orchestune CLI commands (`orchestune dag`, `orchestune provision`, `orchestune dispatch`) and the specification for the task decomposition plan (`decomposition_plan.md`).

---

## 1. Task Decomposition Plan Specification

To split a main development task (a "big rock") into parallelizable subtasks, create a unique Git-ignored path such as `.orchestune/tmp/decomposition-my-task-20260922T120000Z-550e8400/decomposition-plan.md`. The session directory format is `<artifact>-<issue-or-task>-<UTC timestamp>-<random>`; use a UUID or equivalent random value and pass the resulting path explicitly with `--plan`. The CLI's legacy `decomposition_plan.md` default remains available for backward compatibility, but agents must not create fixed-name drafts in the repository root or OS-global `/tmp`.
This file consists of a YAML frontmatter section at the top for metadata and a markdown body below for descriptions.

### Example Format

```markdown
---
title: "One-line summary of the 'big rock' itself"
parent_issue_number: null  # filled in by `orchestune provision` once the parent issue exists (or pre-set if decomposing an existing issue)
parent_issue_source: derived  # "adopted" when adopting an existing issue, "derived" when creating a new EPIC
subtasks:
  - id: setup-database
    description: "Initialize DB schemas and connection pool"
    priority: high
    footprint:
      - src/db/connection.py
    symbols:
      - db.get_connection
    depends_on: []
    overview: "Provide the DB connection layer used across the app."
    acceptance_criteria:
      - "Connection pool initialization test passes"
    proposed_changes:
      - "Add get_connection to src/db/connection.py"
    verification_plan:
      - "uv run pytest tests/test_connection.py"
    shared_contract: db-connection
    writes_shared_contract: true
    issue_number: null  # filled in by `orchestune provision` once this subtask's issue exists

  - id: user-auth
    description: "Implement user authentication endpoints"
    footprint:
      - src/auth/routes.py
    symbols:
      - auth.login_user
    depends_on: [setup-database]
    shared_contract: db-connection
    issue_number: null
---
# Decomposition Plan Description
This plan outlines the steps required to build...
```

### Frontmatter Schema

The top level supports the following fields:

- **`title`** (string, required): A one-line summary of the "big rock" as a whole. `orchestune provision` (see below) uses it to create the parent issue (`[EPIC] <title>`).
- **`parent_issue_number`** (integer or `null`, optional, defaults to `null`): The parent issue's number. When decomposing an existing issue, set this to that issue's number. Otherwise, `orchestune provision` writes it back after creating (or reusing) the parent issue.
- **`parent_issue_source`** (string, optional, defaults to `derived`): Provenance of the parent issue: either `adopted` (adopted a pre-existing issue as parent) or `derived` (created/resolved from the plan's `title`). When `adopted`, title matching is bypassed and the issue is verified and reused based on the issue number and parent marker. Note that frontmatter adoption alone only reuses issues that are already in Orchestune EPIC format; adopting a plain issue for the first time requires `--parent-issue <number>`.
- **`subtasks`** (list of subtasks, required): Each item supports the following fields.

Each subtask item supports the following fields:

* **`id`** (string, required): A unique identifier for the subtask. Used for branch names and issue titles. It must be a string: YAML numbers, booleans, dates, nulls, and lists (e.g. `id: 123`, `id:`, `id: []`) are rejected with an error. Quote the value (`id: "123"`) if you need a numeric-looking ID.
* **`description`** (string, optional, defaults to `""`): A short description of what the task does. Used as input for risk detection.
* **`footprint`** (list of paths, optional, defaults to `[]`): Relative file paths (from the repository root) that this subtask is expected to create, modify, or delete.
* **`symbols`** (list of strings, optional, defaults to `[]`): Function or class names that this subtask will define or modify.
* **`depends_on`** (list of strings, optional, defaults to `[]`): Subtask IDs that must be completed before this subtask can begin. Pass an empty array `[]` if there are no dependencies (omitting the field means the same).
* **`priority`** (string, optional, defaults to `medium`): Subtask priority, one of `high` / `medium` / `low`. Any other value is not an error and is treated as `medium`. Affects the dispatch selection score.
* **`overview`** (string, optional, defaults to `""`): A longer description than `description`, copied into the "Overview" section of the created issue.
* **`acceptance_criteria`** (list of strings, optional, defaults to `[]`): Checklist items copied into the "Acceptance Criteria" section of the created issue.
* **`proposed_changes`** (list of strings, optional, defaults to `[]`): Items copied into the "Proposed Changes" section of the created issue.
* **`verification_plan`** (list of strings, optional, defaults to `[]`): Steps copied into the "Verification Plan" section of the created issue.
* **`risk`** (boolean, optional, defaults to `false`): Setting `true` explicitly flags the subtask as risky regardless of automatic detection (adding `explicit` to its risk reasons). Setting `false` does not disable automatic path/keyword based detection.
* **`shared_contract`** (string, optional, no default): A tag identifying a shared extension point such as a registry or CLI wiring. `orchestune-dag` only compares subtasks judged to actually **write** to the shared file; pure consumers (subtasks that merely `depends_on` the contract and only read/import it) are excluded. Writer pairs become exclusions in the Conflict Graph. Pairs that are also not ordered in the Precedence DAG (neither is reachable from the other) and are not already protected by a `shared-contract` exclusion for the same contract produce a warning that the precedence is unspecified and that the owner / ordering need to be confirmed. Exclusion and ordering are separate facts, and an exclusion edge never generates `depends_on`.
* **`writes_shared_contract`** (boolean, optional, defaults to `false`): Declares that this subtask writes to the `shared_contract` file. Writer status is first auto-detected by matching `footprint` paths against these filename categories:
    * `registry`: filenames containing `registry` / `registration` / `registrar` (e.g. `src/format_registry.py`)
    * `cli-wiring`: `cli.*` / `__main__.*` / `main.*`
    * `public-api`: `__init__.py` / `index.ts` / `index.js` / `index.tsx` / `index.jsx`
    * Shared documents: declaring a `.md` file under the repository-root `docs/` in `footprint` also makes the subtask a writer. A consumer that only reads the document and does not list it in `footprint` is not a writer. `dag_ignore_patterns` does not undo this classification.
    * `dependency-manifest`: `pyproject.toml` / `package.json` / `poetry.lock` / `uv.lock` / `package-lock.json` / `yarn.lock` / `pnpm-lock.yaml` / `Cargo.toml` / `go.mod`

    Auto-detection does not apply to custom filenames outside those categories (e.g. `src/db/connection.py`, `src/custom_hook.py`), so for those you **must set `writes_shared_contract: true`**. Omitting it makes both subtasks count as consumers even when they share the same `shared_contract` tag, and no warning is emitted at all.
* **`execution_profile`** (string or `null`, optional, defaults to `null`): An abstract execution profile name for the agent executing this subtask (e.g. `fast-code`, `complex-code`, `deep-reasoning`). Must be up to 32 characters consisting of lowercase alphanumeric characters, hyphens, and underscores.
* **`issue_number`** (integer or `null`, optional, defaults to `null`): This subtask's issue number. **Do not set this by hand** — `orchestune provision` writes it back after creating (or reusing) this subtask's issue. If it is already set, `orchestune provision` reuses that issue instead of creating a new one.

`model_tier` is retired and is not a supported plan field. Remove it from existing plans and migrate its model choices to target-specific execution profiles; see [Migrating retired model tiers](#migrating-retired-model-tiers).

### Plan Lifecycle and Parent Issue Persistence (Option b)

`decomposition_plan.md` acts as a local draft/working file during the drafting, DAG validation, and user review stages (Stages 1–3).
When `orchestune provision` (Stage 4) runs, the parent (EPIC) issue is created or adopted. After all subtasks have been created or reused, the plan is projected to manifest format (`plan_format: manifest-v1`) and synchronized in a single step into the parent issue body within an `<!-- orchestune:decomposition-plan -->` block. Prose and footprints are omitted from provisioned subtasks in the manifest to ensure the parent stays well within GitHub's 65,536-character limit. Preflight verification ensures the projected body fits before any issues are created or mutated. Older parent issues containing full plans are automatically migrated to this manifest format on subsequent `provision`, `replan`, or `remediation` writes.

- **Parent Issue Persistence and Child Issue Source of Truth**:
  Even if an AI agent's disposable worktree is removed and the local `decomposition_plan.md` is lost, the plan structure is retained in the parent issue body on GitHub. For provisioned subtasks, however, the child issue body is the canonical source of truth for prose (`overview`, `proposed_changes`, `acceptance_criteria`, `verification_plan`) and Footprint metadata (`footprint`, `symbols`).
- **Safe Recovery from Lost Plan Files**: Omit `--apply` to validate the parent and child Issues and show the destination without writing the plan.
  1. Run `orchestune provision --restore-plan <parent_number> --apply` (and optionally `--plan <output_path>` or `--template <template_path>`) to reconstruct `decomposition_plan.md`. For provisioned entries, prose and footprints are restored directly from child issue bodies (never falling back to stale prose in the parent), while unprovisioned entries retain parent plan values. Because the restored local plan contains all subtasks inline, any `plan_format: manifest-v1` from a manifest parent is dropped.
  2. The parent plan structure and child bodies/metadata (`id`, `description`, `depends_on`, shared metadata, etc.) are strictly reconciled; any mismatch or missing child issue results in a fail-closed rejection.
  3. Before writing the output file, the parent and fetched child issues are re-read; if any concurrent modification is detected, restoration aborts without modifying the output file (no distributed transaction is formed; full concurrent point-in-time snapshot consistency is not guaranteed). Existing output files are atomically replaced via a temporary file and are never corrupted on failure.
  4. If a child issue body does not conform to the template structure (for example, an existing issue adopted as a repair task), manually format the child issue body to match the template structure and retry. Note that during `orchestune provision`, preflight validation (`validate_reversible_subtask`) rejects empty items, trailing whitespace, embedded newlines, and reserved placeholder items like '特になし', ensuring that non-reversible plans cannot be provisioned.
  5. If re-running `orchestune provision` after restoring the plan file, specify `--parent-issue <parent_number>` and first run without `--apply` to preview and confirm that existing child issues will be reused.
- **A Stale Local Plan Never Overwrites the Parent Plan**: when the parent plan has a subtask with an `issue_number` whose `id` is missing from the local plan (for example, a task added to the parent plan directly), `orchestune provision` stops with exit code 3 before creating any child issue and leaves the parent issue body untouched. Restore the plan with `orchestune provision --restore-plan <parent_number> --apply` and rerun. Parent plan entries without an `issue_number` do not trigger this stop.
- **Concurrent Big Rocks**:
  To manage multiple big rocks in parallel, specify separate plan paths (e.g. `orchestune provision --plan plans/rock-a.md`) or manage them in isolated worktrees. Since each big rock's plan is persisted directly in its corresponding parent issue body, they remain cleanly separated and never conflict.
- **`orchestune-dispatch` Does Not Read Plan Files**:
  `orchestune-dispatch` reconstructs the Precedence DAG and Conflict Graph exclusively from the Footprint YAML blocks embedded within the child GitHub Issue bodies (`subtask_id`, `depends_on`, `footprint`, `symbols`, `shared_contract`, `writes_shared_contract`, etc.). It never reads `decomposition_plan.md`. Therefore, dispatching, parallel execution, self-healing, and merge integration remain completely intact even if the local plan file is absent.

> [!NOTE]
> `id` is the only required field. Parsing fails with an error if `id` is missing or blank.
> Every other field may be omitted and falls back to the default above. However, omitting `description` or `footprint`
> makes the parser emit a warning log, because risk detection and footprint conflict detection lose accuracy — specifying both is recommended in practice.

> [!NOTE]
> `orchestune provision`'s issue-number write-back (`parent_issue_number` and each subtask's `issue_number`) assumes **standard block-style YAML** for the `subtasks:` list, as shown in the format example above — each subtask spelled out across multiple `- key: value` lines with unquoted, bare-identifier keys. Single-line flow-style mappings (`- {id: task-a, ...}`) are also supported, but non-standard forms — a flow mapping split across multiple physical lines, or quoted keys (`"id": task-a`) — are not guaranteed to work. Write approved plans using the standard forms shown above.

---

## 2. Provisioning Issues (orchestune provision)

Files GitHub Issues from an approved `decomposition_plan.md`: `title` becomes the parent issue, and each subtask becomes a child issue (sub-issue). Issue bodies are rendered from `.github/issue_template.md`'s placeholder rules, subtasks are filed in `depends_on` topological order, and the native parent/blocked-by relationships are set via `--parent`/`--blocked-by`-equivalent operations. Every resolved issue number is written back into `decomposition_plan.md`'s frontmatter (`parent_issue_number`, each subtask's `issue_number`) as soon as it is known, and after all subtask numbers are confirmed, the plan is projected to a lightweight manifest (`plan_format: manifest-v1`) and synchronized into the parent issue's `<!-- orchestune:decomposition-plan -->` body block in a single final step. This makes the command **idempotent** (a subtask that already has an issue is never recreated) and **resumable after a partial failure** (if subtask N fails, re-running does not duplicate subtasks 1..N-1).

```bash
# Preview only (nothing is written to GitHub; prints the generated body/labels)
orchestune provision --plan decomposition_plan.md

# Actually file the issues
orchestune provision --apply --plan decomposition_plan.md
```

### Major Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--plan <path>` | `decomposition_plan.md` | Path to the decomposition plan to provision from. |
| `--template <path>` | `.github/issue_template.md` | Path to the issue body template. |
| `--apply` | `False` | Choose whether to actually create issues on GitHub and write back numbers, or just preview them (dry-run). |
| `--parent-issue <number>` | none | Attach subtasks to this existing issue as their EPIC parent, instead of creating/reusing one derived from `title`. See "Attaching to a pre-existing EPIC issue" below. |

### Attaching to a pre-existing EPIC issue (`--parent-issue`)

If the parent issue already has the Orchestune EPIC format (title starting with `[EPIC] ` and the parent marker embedded in the body), specifying `parent_issue_number: <number>` and `parent_issue_source: adopted` in the plan frontmatter is sufficient. If the existing issue is not yet an Orchestune EPIC, the first provision run requires `--parent-issue <number>` on the command line (including in preview):

```bash
orchestune provision --apply --plan decomposition_plan.md --parent-issue 123
```

When `--parent-issue` is passed, the target issue is normalized in place if it doesn't already look like an Orchestune EPIC — its existing content is preserved, and the `[EPIC] ` prefix / parent marker are added as needed. No title match against the `title` frontmatter field is required.

Running with `--parent-issue` automatically persists `parent_issue_source: adopted` into `decomposition_plan.md`'s frontmatter. **Subsequent `orchestune provision` runs therefore no longer require `--parent-issue` to be passed again**; they will automatically reuse the adopted parent and existing child issues. If an adopted parent issue does not exist, provisioning halts with an error instead of silently creating a duplicate parent.

> [!NOTE]
> When running `orchestune-dispatch`, continue to pass `--parent-issue <number>` to enable two-tier merge integration into the parent branch (`parent/issue-<number>`).

### Provisioning Rules

* **Labels**: `status:queued` if `depends_on` is empty or every dependency is already `status:done`; otherwise `status:blocked`. `priority:high`/`medium`/`low` follows `priority`; `risk: true` adds `risk:flagged`.
* **Idempotency check order**: (1) reuse the subtask's `issue_number` if already set; (2) otherwise search the parent's existing child issues for one whose body embeds a matching `subtask_id` in its Footprint YAML block, and reuse it if found; (3) only create a new issue if neither matches.
* Requires the `gh` CLI to be installed and authenticated (`orchestune bootstrap` verifies this beforehand). See the [orchestune-provision skill](../../skills/orchestune-provision/SKILL.md) for the fallback procedure when `gh` is unavailable.

---

## 3. DAG Validation (`orchestune dag`)

Builds a Precedence DAG from explicit `depends_on` declarations, validates that it is acyclic, and separately displays the symmetric Conflict Graph inferred from `footprint`, `symbols`, and shared-contract metadata.
While AI agents normally run this check automatically, you can also run it manually:

```bash
# Using the core CLI command
orchestune-dag --plan decomposition_plan.md

# Or using the wrapper command
orchestune dag --plan decomposition_plan.md
```

### Major Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--threshold <float>` | - | Similarity-conflict threshold in `[0, 1]`. When omitted, falls back to the `dag_similarity_threshold` config-file setting (see below) if set, otherwise to `0.2` (`orchestune.dag.similarity.DEFAULT_SIMILARITY_THRESHOLD`). Values outside `[0, 1]` (including `nan`/`inf`) are rejected with an error. |

### Configuration File Options

Like `orchestune-dispatch` (§4), `orchestune-dag` also reads `orchestune.toml` / `pyproject.toml`'s `[tool.orchestune]` table (same discovery order: `orchestune.toml` first, then `pyproject.toml`).

| Setting | Default | Description |
| :--- | :--- | :--- |
| `dag_ignore_patterns` (or `dag-ignore-patterns`) | `[]` | List of regex strings matched only against `footprint` paths; `symbols` always remain in the similarity-scoring input. A matching path is excluded, in addition to the built-in ignore list (`pyproject.toml`, `poetry.lock`, `uv.lock`, `logging.py`, `logger.py`, `config.py`, `settings.py`), from similarity Conflict Edge scoring, heuristic shared-contract-hotspot conflicts, and automatic `shared-document` conflict detection. A pair can still conflict through another unignored path or a shared `symbols` entry. Explicit `shared_contract` writer conflicts and the independent writer warning are unaffected. The Precedence DAG contains only explicit `depends_on` edges, so this setting cannot affect `DagCycleError`. Empty strings are rejected because they match every path. |
| `dag_hotspot_patterns` (or `dag-hotspot-patterns`) | `[]` | List of regex strings defining additional repository-specific shared-contract hotspot paths (for example, `'(^|/)mod\.rs$'` or `'(^|/)routes\.rb$'`). Matching paths are classified under the `custom` hotspot category in addition to the built-in categories (`registry`, `cli-wiring`, `public-api`, `dependency-manifest`). Invalid regexes, non-lists, or empty strings are rejected with `ConfigError`. |
| `dag_hotspot_ignore_patterns` (or `dag-hotspot-ignore-patterns`) | `[]` | List of regex strings excluding matching paths from built-in/custom hotspot categorization and the shared-document writer heuristic. Unlike `dag_ignore_patterns`, this only affects shared-contract hotspot detection and leaves similarity scoring unchanged. Invalid regexes, non-lists, or empty strings are rejected with `ConfigError`. |
| `dag_similarity_threshold` (or `dag-similarity-threshold`) | `0.2` | Persisted fallback for `--threshold` (see above), a float in `[0, 1]`. Also read by `orchestune provision`'s own Conflict Graph computation from the same config file, so a threshold tuned here isn't silently ignored there. Note: both `orchestune-dag` and `orchestune provision` resolve the repository root via the shared `resolve_repo_root()` helper, which walks up to the enclosing Git repository — so even when `--plan` points to a file nested below the repository root, both tools locate the same repository-root config consistently. |

#### Example Config (`orchestune.toml`)

```toml
dag_ignore_patterns = ['(^|/)package\.json$', '(^|/)generated/']
dag_similarity_threshold = 0.35
```

> [!WARNING]
> `dag_ignore_patterns` entries are regular expressions read from TOML, not literal path fragments. Prefer TOML **literal strings** (single quotes, `'...'`) as shown above: backslashes are taken verbatim, so `\.` is written exactly as the regex intends.
> If you use a TOML **basic string** (double quotes, `"..."`) instead, the backslash is *also* a TOML escape character, so every regex backslash needs its own escape — a regex `\.` must be written `"\\."`. `"(^|/)package\\.json$"` (basic string) and `'(^|/)package\.json$'` (literal string) compile to the exact same regular expression. A bare `"\."` inside a basic string is rejected by the TOML parser as an invalid escape sequence, not merely as "the wrong regex".

### Key Checks & Warnings
One run can show the shared-contract heading and the missing footprint / symbols heading at once. A heading is omitted when that group is empty. Warnings outside those two groups are printed under 「その他」. `--json` keeps a single `warnings` array, contract warnings followed by existence warnings, and does not add heading fields.
* **`DagCycleError`**: Raised if there is a circular dependency within `depends_on`.
* **Conflict edges**: Similarity across `footprint` / `symbols`, shared-contract writer detection, and exact normalized-path matches of `.md` documents under the repository-root `docs/` (`reason=shared-document`, `resources` = the shared document paths) produce symmetric exclusions independent of priority or ID. Different documents (another file in the same directory, or the other language's file) are not exclusive from document detection alone: to keep a contract from being edited concurrently, declare the same `shared_contract` as an explicit writer, and add `depends_on` if ordering is also required. Document conflicts never generate `depends_on` and do not change the similarity threshold. Text output lists dependency and conflict edges in one `Edges` table, told apart by its `Kind` column (`dependency` or `conflict`; a conflict's `From`/`To` pair is unordered); `--json` separates `precedence_edges` from `conflict_edges` (the compatibility `edges` key contains precedence only).
* **Shared-contract writer warning**: A non-blocking warning accompanies the Conflict Edge when writers are not ordered in the Precedence DAG.
* **Existence Verification (`footprint`/`symbols`)**: Warns when a declared `footprint` path or `symbols` entry cannot be confirmed to exist in the current codebase (e.g. `<subtask-id>: footprintに実在しないパスがあります` / `<subtask-id>: symbolsが実コードベースに見つかりません`). This is not necessarily an error — a `footprint` path about to be created for the first time is always reported this way, but a not-yet-existing `symbols` entry is only reported when verification actually ran, which requires an existing, successfully-parsed supported source file (Python `.py`, TypeScript/JavaScript `.ts`/`.tsx`/`.js`, Rust `.rs`, or Go `.go`) in the footprint *and* no unparseable existing file anywhere in it (even one file with a syntax/encoding error means verification is silently skipped for the whole subtask). When verification didn't run, no `symbols` warning appears at all — that silence does not mean the symbol was confirmed. See the [`orchestune` skill](../../skills/orchestune/SKILL.md)'s Stage 2 for the full triage guidance (typo/wrong path vs. a missed `footprint` declaration).
* **Risk Flags**: Flags are set if potential security risks (credentials, subprocesses) are detected.

---

## 4. Running the Dispatcher (`orchestune dispatch`)

Once the plan is finalized and approved, start the dispatcher to allocate subtasks to agents and begin development:

```bash
# Dry-run (preview execution plan without creating worktrees or updating labels)
orchestune-dispatch

# Apply (run dispatch cycle: create worktrees, update labels, launch agents)
orchestune-dispatch --apply
```

### Progress and result files

stdout displays flushed progress with a run ID, parent, mode and phase, including on pipes. Final JSON is saved atomically; read the absolute `report saved` path. `report target` is only the intended path. Migrate `dispatch | jq` and JSON redirects to file reads. The JSON schema and GitHub Step Summary stay unchanged.

TOML `report-dir` defaults to `.orchestune/reports/dispatch`, resolved from the primary checkout even in linked worktrees. Each run saves `parent-<N>/<UTC YYYYMMDDTHHMMSSZ>-<UUID>/result.json`. `ORCHESTUNE_DISPATCH_REPORT_PATH` overrides it with an unused file path, relative to invocation cwd or absolute. Existing results, symlinks, empty values, directories and business-state/lock paths are rejected. Reruns need fresh paths; never select the newest file or reuse an earlier result.

The default preview skips dispatch actions while saving local results and creating report directories/locks. `planned` means dry-run selection; `launched` means the launch procedure completed, not task completion (`local` is a dummy target). Progress failure does not stop result saving.

The dedicated `<result-name>.report.lock` remains beside the result, including for explicit paths. Exclusion covers cooperating dispatch runs; unrelated external writers are outside this guarantee. Do not remove a lock while other executions may use it.

Preserve the exit code before reading the current run result. These examples handle nonzero exits under Bash `set -e` and PowerShell native error promotion:

```bash
session_dir=$(./scripts/create-session-dir.sh dispatch-result 100)
result_path="$session_dir/dispatch-result.json"
dispatch_code=0
ORCHESTUNE_DISPATCH_REPORT_PATH="$result_path" orchestune-dispatch -p 100 || dispatch_code=$?
if [ -f "$result_path" ]; then jq . "$result_path"; else echo "report not created" >&2; fi
# dispatch_code remains available under set -e; file existence alone is not success.
```

```powershell
$sessionDir = .\scripts\create-session-dir.ps1 dispatch-result 100
$resultPath = Join-Path $sessionDir 'dispatch-result.json'
$env:ORCHESTUNE_DISPATCH_REPORT_PATH = $resultPath
$savedPreference = $PSNativeCommandUseErrorActionPreference
try {
    $PSNativeCommandUseErrorActionPreference = $false
    orchestune-dispatch -p 100
    $dispatchCode = $LASTEXITCODE
} finally {
    $PSNativeCommandUseErrorActionPreference = $savedPreference
    Remove-Item Env:ORCHESTUNE_DISPATCH_REPORT_PATH
}
if (Test-Path -LiteralPath $resultPath -PathType Leaf) { Get-Content -Raw $resultPath | ConvertFrom-Json }
else { Write-Warning 'report not created' }
```

A nonzero run can still save a complete failure report. Argument/configuration errors, output reservation failure and exceptions before a complete cycle report may leave no file (`report not created`). Check exit code and JSON: 0 success, 1 fatal/save failure, 2 retryable failure (or argument/configuration error). File existence alone is not success. There is no automatic retention; `.orchestune/reports/` is ignored here.

### Major Options

Routine dispatch execution uses the following major CLI options. Detailed parameters (rate limits, token budgets, timeouts, paths, etc.) are configured via configuration files (`orchestune.toml`) or environment variables.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--parent-issue <int>` / `-p <int>` | - | The parent GitHub Issue number coordinating this plan. If omitted, inferred from the current Git branch name (`parent/issue-<N>`). If neither is available, startup fails with an error. Created sub-issues will link to this parent. |
| `--apply` | `False` | Choose whether to actually execute actions (worktree setup, API calls) or preview them (dry-run). |
| `--dispatch-target {local,cloud-routine,codex-cloud,claude-cli,agy-cli,codex-cli,grok-cli,auto}` | auto-selected (non-CI: `auto` / GitHub Actions: `cloud-routine`) | Target environment to launch agents. When unspecified, resolved from configuration file or auto-selected from runtime environment (`GITHUB_ACTIONS`). `auto` detects a local CLI on `PATH`. `local` gives the backward-compatible no-op dummy (for tests/dry-runs). |
| `--max-concurrent <int>` | `2` (when unset in config) | Maximum number of subtask agents running concurrently. CLI argument overrides configuration file setting. |
| `--profile <name>` | - | Override the task execution profile (e.g. `balanced`, `fast-code`, `complex-code`, `deep-reasoning`) for this entire run, taking precedence over the profile in task metadata. |
| `--child-review-gate {required,off}` | - | Child sub-issue review gate mode (`required` or `off`). When omitted, falls back to config file (`child-review-gate`), env var (`ORCHESTUNE_CHILD_REVIEW_GATE`), or default `required`. `off` skips verification with a warning. See [§4.5](#45-child-review-evidence-gate-and-layer-2-semantic-review-gate). |
| `--final-acceptance-review {advisory,off}` | - | Advisory final-PR acceptance request (default `advisory`); independent of Layer 1/2. See §4.5. |
| `--semantic-review-mode {required,advisory,off}` | - | Layer-2 integration-PR semantic review mode (`required`, `advisory`, or `off`). When omitted, falls back to config file (`semantic-review-mode`), env var (`ORCHESTUNE_SEMANTIC_REVIEW_MODE`), or default `required`. `off` skips verification. See [§4.5](#45-child-review-evidence-gate-and-layer-2-semantic-review-gate). |
| `--force-integration-review` | - | Forces layer-2 integration-PR review even when a single child task qualifies for the Fast-Path. |
| `--allow-unsafe-agent-execution` | `False` | Explicitly permits bypassing approvals and sandboxing (full-permission execution) for local CLIs (`claude-cli`, `agy-cli`, `codex-cli`, `grok-cli`, and when `auto` detects an installed CLI). Required when launching with `--apply`. Preview succeeds without this flag and does not launch an agent. A preview without the flag warns that apply needs it. Preview success does not authorize or guarantee a later apply. For safety, this flag is accepted only via CLI (prohibited in configuration files). `--apply` without this flag fails closed with an error explaining why the target was selected. |

### Local Continuous Loop (`--loop`)

A mode that automatically continues dispatch cycles in a single command until the parent Issue completes, a limit is reached, or human intervention is required.

```bash
orchestune dispatch --apply -p <N> --loop
```

#### CLI-Only Options (Not Configurable in `orchestune.toml`)

| Option | Default | Description |
| :--- | :--- | :--- |
| `--loop` | `False` | Continuously run dispatch cycles until parent completion, limit reached, or human intervention required. |
| `--interval <int>` | - | Seconds to wait between cycles (integer >= 1; default `60`). |
| `--max-cycles <int>` | - | Maximum number of cycles to run (integer >= 1; default unlimited / `None`). |
| `--max-duration-seconds <int>` | - | Maximum runtime in seconds (integer >= 1; default `28800` = 8 hours). |
| `--max-consecutive-errors <int>` | - | Maximum consecutive cycle errors allowed (integer >= 1; default `3`). |
| `--bell` | `False` | Ring the terminal bell (`\a`) on exit. |

#### Fail-Closed Constraints

- `--loop` requires `--apply` (dry-run is not allowed). For read-only monitoring, use `orchestune status -p <N> --watch` or `orchestune status -p <N> --dispatch-report <path>`.
- `--interval`, `--max-cycles`, `--max-duration-seconds`, `--max-consecutive-errors`, and `--bell` cannot be used without `--loop`.
- The `ORCHESTUNE_DISPATCH_REPORT_PATH` environment variable cannot be used with `--loop`.

#### Monitoring & Status Commands

- Real-time parent Issue / worktree monitoring: `orchestune status -p <N> --watch` (or `orchestune status --watch` for all worktrees)
- Saved-report parent integration status: `orchestune status -p <N> --dispatch-report <result.json>` (`--dispatch-report` and `--watch` cannot be used together)
- Detailed blocked tasks: `orchestune blocked -p <N> --detail`

#### Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Parent Issue completed (`final_pr_ready` / `parent_closed` / `already_closed`) |
| `1` | Authentication error (stops immediately on `ForgeAuthError`) or consecutive error limit reached (`--max-consecutive-errors`) |
| `2` | Invalid configuration/arguments, non-parent Issue target (child Issue, standalone Issue with 0 children, or nonexistent Issue), or `.dispatch-loop.lock` contention (another `--loop` is running in the same repository) |
| `3` | Human intervention required (`final_pr_conflict` / `unsafe_final_pr` / 0 child Issues / 0 runnable or active tasks with only blocked/human-intervention tasks remaining) |
| `4` | Limit reached (`--max-cycles` or `--max-duration-seconds`, including when a cooldown expiry exceeds the duration limit) |
| `130` | Safe stop on 1st `SIGINT` / `SIGTERM` (`SIGBREAK` on Windows); 2nd signal raises `KeyboardInterrupt` for forced stop |

#### Operational Behavior

- **`usage_limit_cooldowns` integration**: Wait time is automatically extended until cooldown expiry only when `active_worktrees` is 0; while tasks are still running, `--interval` is kept so completion collection is not delayed.
- **`Ctrl+C` safe stop**: The 1st signal stops safely without interrupting an in-progress cycle (exits immediately if waiting between cycles); the 2nd signal forces termination.
- **Notifications**: External notification command hooks are not provided. Compose with shell exit codes (e.g., `orchestune dispatch --apply -p <N> --loop; code=$?; ...`) and `--bell`.

### Configuration File (`orchestune.toml`) for Detailed Settings

Non-routine options (storage paths, rate limits, timeouts, reviewer selection, consistency loops, etc.) are centralized in the repository's configuration file (`orchestune.toml` or the `[tool.orchestune]` section of `pyproject.toml`). Copy the template with `cp orchestune.toml.example orchestune.toml`. Keep the real file as untracked local configuration and publish shared changes through `orchestune.toml.example`.

#### Migrating retired model tiers

`model_tier` is retired. Remove it from decomposition plans and select an `execution_profile` instead. Define the model separately for each dispatch target under `[execution_profiles.<profile>.<target>]`.

- **Tier only:** Create a dedicated profile for the former tier (for example, `tier-strong`), add a target table with the intended `model` for each target that will run the task, and set the task's `execution_profile` to that profile. For each target, explicitly copy `reasoning_effort` from the same target in the profile selected by `default_execution_profile` in your old configuration. Profiles do not inherit individual fields, so omitting `reasoning_effort` leaves it unset and defers to that execution target's default behavior. If the old default profile had no `reasoning_effort` for a target, leave it unset. Record the old default profile's values before you edit or remove it. The previous per-target defaults are listed in the [`model_tiers` table before its retirement](https://github.com/Saltmu/orchestune/blob/95822058eec1243bdec3d13b710a64dee05597ab/orchestune.toml.example#L145-L164).
- **Profile plus tier:** Copy the existing profile to a dedicated profile so other tasks keep their current settings. For each target, replace `model` with the model previously selected by the tier and retain that target's existing `reasoning_effort`. Set the task's `execution_profile` to the dedicated profile.

Check each target's resolved values with a dry-run dispatch, for example `orchestune-dispatch -p <N> --dispatch-target claude-cli --allow-unsafe-agent-execution`. Read that run's saved `result.json` and inspect `execution_selections` for the task's `profile`, `model`, and `reasoning_effort`; repeat for every target used by the plan.
For tasks intended to use high reasoning with `Luna` or `HIGH` with Gemini Flash, verify the effective `model` and `reasoning_effort` for each target in the dispatch result. Merely setting `reasoning_effort = "high"` in an `agy-cli` profile does not confirm that Flash `HIGH` is active.

#### Configuration File Settings

| Setting Key | Default | Description |
| :--- | :--- | :--- |
| `reviewer-bot` | `"auto"` | Reviewer requested after implementation (`"auto"`, `"claude"`, `"codex"`). `auto` uses the sole review CLI on PATH when exactly one is installed; otherwise it maps Claude targets to Codex, and Codex/agy/Grok targets to Claude. Override the mapping per target with `[reviewer_by_target]` (below); an explicit `"claude"`/`"codex"` always wins. |
| `ci-command` | `"./scripts/local-ci.sh"` | The CI command the Integrator runs on the integration branch (a shell-like string parsed with shlex or string list, e.g. `"make ci"`). Set this explicitly when the platform default script is absent; apply dispatch otherwise exits with code 2 before reserving reports. |
| `ci-evidence-source` | `"local"` | CI evidence source accepted by `orchestune complete` (`"local"`, `"remote"`, `"local-or-remote"`, `"local-fast-and-remote"`). `"local-fast-and-remote"` accepts local `fast` evidence only when remote Required Checks (`full`) also pass during `orchestune complete` (falling back fail-closed to local `full` when offline or remote checks are unavailable; child PRs targeting `parent/**` without Branch Protection require explicit `required-ci-checks`). |
| `required-ci-checks` | `[]` | List of non-empty remote CI check names required by `orchestune complete` when `ci-evidence-source` is `"remote"`, `"local-or-remote"`, or `"local-fast-and-remote"`. Allows explicit check enforcement even on `parent/**` child PRs without Branch Protection. |
| `child-review-gate` | `"required"` | Child sub-issue review gate mode (`"required"`, `"off"`). Verifies review evidence (`verdict=pass`, SHA match) before merging to parent branch. `"off"` skips verification with a warning. |
| `final-acceptance-review` | `"advisory"` | One request per final PR/head, posted after that head's CI has finished; `"off"` disables it. CLI > TOML > `ORCHESTUNE_FINAL_ACCEPTANCE_REVIEW` > default. |
| `semantic-review-mode` | `"required"` | Layer-2 integration-PR semantic review mode (`"required"`, `"advisory"`, `"off"`). Default is `"required"`. |
| `stale-read-gate` | `"advisory"` | Compares recorded reads with integration changes (`"advisory"`, `"required"`, `"off"`). `required` is allowed only when Layer-2 review is required and enabled. |
| `force-integration-review` | `false` | Forces layer-2 integration-PR review even when a single child task qualifies for the Fast-Path. |
| `semantic-review-provider` | `"auto"` | Layer-2 semantic review provider (`"auto"`, `"claude"`, `"codex"`). |
| `semantic-fix-provider` | `"auto"` | Layer-2 semantic fix provider (`"auto"` or a configured dispatch target). |
| `semantic-review-trigger` | `"pr-comment"` | Layer-2 semantic review trigger mechanism (`"pr-comment"`). |
| `max-semantic-review-rounds` | `3` | Maximum review rounds for layer-2 semantic review (1..5). Escalates on exceedance. |
| `max-semantic-fix-retries` | `2` | Maximum retry attempts for layer-2 semantic fix jobs (0 disables automatic fixes). |
| `semantic-review-timeout-seconds` | `1800` | Timeout per layer-2 semantic review round in seconds (default: 30 minutes). |
| `semantic-review-ack-timeout-seconds` | `600` | Seconds a review request may go without any reviewer activity before the attempt stops as `review_not_acknowledged` (default: 10 minutes; never longer than `semantic-review-timeout-seconds`). |
| `semantic-review-auto-retry` | `false` | Opt in to one extra review request for a request nobody acknowledged. Never retries once the reviewer showed activity. |
| `semantic-review-retry-backoff-seconds` | `300` | Seconds after the ack deadline before the opt-in retry is posted (0 retries at the deadline). |
| `semantic-fix-timeout-seconds` | `1800` | Timeout per layer-2 semantic fix job in seconds (default: 30 minutes). |
| `semantic-ci-timeout-seconds` | `1800` | Timeout for local CI verification bound to fixed head in seconds (default: 30 minutes). |
| `semantic-attempt-timeout-seconds` | `7200` | Timeout for the entire integration attempt across all rounds, fixes, and CI in seconds (default: 2 hours). Escalates on exceedance. |
| `max-launches-per-window` | unset (no limit) | Time-based launch cap within `window-seconds`. Unset: no cap (concurrency via `max-concurrent` is the primary control; token budget, conflicts, etc. still apply). `0`: launches are prohibited, while label updates, GC and other processing still run. `1` or more: maximum launches per window. Omit the key to leave it unset (TOML has no null). |
| `window-seconds` | `7200` | Sliding window in seconds (default 2 hours) for the launch cap, `max-tokens-per-window` aggregation, aging normalization, and launch-history retention. |
| `deviation-buffer-lines` | `5` | Allowed line modifications buffer outside the declared footprint to prevent live-locks. |
| `max-recompute-retries` | `2` | Maximum runtime Conflict Graph recomputation retries after a footprint deviation is detected. Exceeding it falls back to forced serialization (force-serial). |
| `task-timeout-seconds` | `7200` | Seconds after which a dispatch-launched task is treated as timed out. `0` disables timeout reclamation. Interactive claims are never reclaimed by the timeout (the GC zombie reclaim excludes them). Local executions are reclaimed after a WIP backup; an external (cloud) execution whose stop cannot be confirmed keeps its `active_worktrees` slot and handle and is sent to `status:blocked-human-review` instead. Normal tasks longer than 2 hours are reclaimed and requeued (up to `max-task-reclaims`, then `status:blocked-human-review`), so extend this value in `orchestune.toml` for long-running work. |
| `max-task-reclaims` | `3` | Maximum number of times the zombie/timeout GC may return the same task to `status:queued`. Once exceeded, the task moves to `status:blocked-human-review`. |
| `early-death-window-seconds` | `120` | Treat a no-commit local process exit within this many seconds of launch as a transient startup failure. |
| `max-early-death-retries` | `2` | Maximum automatic requeues for transient startup failures. The next no-commit exit escalates to `status:blocked-human-review`. |
| `early-death-backoff-seconds` | `60` | Base delay for an early-death requeue. Each retry doubles the previous delay. |
| `max-usage-limit-retries` | `2` | Maximum additional launches after a `claude-cli` run ended on its session usage limit (`You've hit your session limit` / `usage_limit_reached`). Counted separately from reclaims, early-death and review-timeout requeues. `0` disables automatic relaunch; once exhausted the task escalates to `status:blocked-human-review` as a usage-limit stop. |
| `usage-limit-backoff-seconds` | `900` | Base delay (doubled per retry) used when the reset time cannot be determined. Must be 1 or more. |
| `usage-limit-reset-grace-seconds` | `30` | Extra seconds added to a determined reset time before the task is relaunched. |
| `usage-limit-timezone` | `None` | IANA timezone (e.g. `Asia/Tokyo`) used to read wall-clock resets such as `resets 1pm`. Unset means such resets are treated as *unknown* (never as UTC) and the backoff applies. A timestamp with an offset is always preferred. While a limit is active, no `claude-cli` task from the same ledger is launched; other targets are unaffected. |
| `zombie-gc` | `true` | Enable zombie process detection and reclamation. |
| `skip-readiness-check` | `false` | Skip the pre-flight readiness check (discipline docs and CI) in the `orchestune-readiness` skill. Does not affect standalone `orchestune doctor` or dispatch preflight checks. |
| `max-tokens-per-window` | `None` | Quota limit: maximum total tokens consumed across completed tasks within `window-seconds`. Pauses new launches when reached. |
| `max-tokens-per-task` | `None` | Per-task limit: maximum token consumption allowed for a single subtask before escalating to `status:blocked-human-review`. |
| `local-cmd` | `None` | Command template for dispatching to a local target. Available placeholders: `{issue_number}`, `{subtask_id}`, `{branch_name}`, `{worktree_path}`, `{model}`, `{reasoning_effort}`, `{profile}`, and `{reviewer_bot}`. |
| `routine-id` | `None` | Cloud Routine ID for `cloud-routine` target. The `ORCHESTUNE_ROUTINE_ID` environment variable takes precedence. |
| `codex-cloud-env` | `None` | Codex Cloud environment ID for `codex-cloud` target. The `ORCHESTUNE_CODEX_CLOUD_ENV` environment variable takes precedence. |
| `consistency-mode` | `"off"` | Additional repository-wide consistency loop (`"off"`, `"shadow"`, `"repair"`). |
| `consistency-repair-code` | `[]` | List of finding codes or command codes allowed in the `repair` loop. |
| `consistency-max-repair-passes` | `1` | Maximum guarded repair/re-observation passes per dispatch cycle (1-5). |
| `report-dir` | `.orchestune/reports/dispatch` | Automatic result root, relative to primary checkout; overridden per run by `ORCHESTUNE_DISPATCH_REPORT_PATH`. |
| `run-state-path` | `"run_state.json"` | Where the run state carried across dispatch cycles is persisted. Relative paths resolve against the primary checkout root. |
| `worktree-root` | `"worktrees"` | Root directory for agent worktrees. Relative paths resolve against the primary checkout root. |
| `log-dir` | `"logs"` | Directory where agent execution logs are stored. |
| `events-log-path` | `"events.jsonl"` | File path for dispatch event logging. |
| `not-needed-review-state-path` | `"not_needed_review_state.json"` | State file for pending not-needed reviews on Cloud Routine targets. |
| `not-needed-review-timeout-seconds` | `86400` | Timeout in seconds for pending not-needed reviews. |
| `integration-dependency-timeout-seconds` | `600` | Upper bound in seconds for one Integrator dependency preparation (`uv sync`). Positive integers only. |
| `integration-ci-timeout-seconds` | `1800` | Upper bound in seconds for one Integrator CI command. The effective wait is `min(this, remaining cycle time)`. |
| `integration-cycle-timeout-seconds` | `3600` | Execution budget in seconds for one parent Issue's integration cycle (lock wait, preparation, merge, dependencies, CI, PR handling, finalization). Created once per cycle on a monotonic clock. |
| `integration-cleanup-timeout-seconds` | `30` | One independent budget in seconds for stopping processes, draining output, rolling back and recording after the deadline. It is not renewed per step. |
| `integration-command-timeout-seconds` | `60` | Upper bound in seconds for one auxiliary `git`/`gh` command inside the cycle. |
| `max-integration-timeout-retries` | `2` | Automatic retries after a **confirmed** integration timeout (3 attempts by default). `0` makes the first timeout terminal. |
| `integration-timeout-backoff-seconds` | `60` | Wait before the first retry; the second waits twice as long (60 s, then 120 s by default). |
| `default_execution_profile` | `"balanced"` | Default profile name when none is specified by task or CLI. |

The default self-healing allowlist is intentionally separate from `consistency-repair-code`. It contains `status.blocked-with-resolved-dependencies`, `status.primary-status-conflict`, `execution.requeue`, `execution.update-bookkeeping`, and `execution.reclaim`, preserving the status promotion/reconciliation, state recovery, and GC behavior that predates the optional loop. Codes that reached a built-in repair pass are not attempted again by the later repository-wide repair loop; commands that appeared only as planner candidates remain eligible for the user allowlist. Opted-in execution commands use the same guarded GC and recovery handlers as the built-in boundaries.

Use `off` for unchanged behavior, `shadow` to inspect additional start/end findings, `repair` with no repair codes to inspect final dispositions without enabling a new policy, and then a limited set of `consistency-repair-code` options to opt in. `--apply` permits the established repairs and opted-in policies to mutate; preview does not persist repairs or apply them externally (GC output is a preview and recovery may update only ephemeral in-memory preview bookkeeping).

Inspect `consistency.scans`, `consistency.repair_passes`, and `consistency.repair_outcomes` in the saved dispatch JSON or `events.jsonl`. Outcomes are `resolved`, `unresolved`, `deferred`, `failed`, or `observation-unknown`. Unknown/stale observations and non-repairable findings remain visible without being mutated. A skipped command-level result caused by dry-run or a failed live precondition is represented by the finding's final disposition; there is no fallback to an old phase-owned repair path. A failed partial status transition leaves its Intent journal beside `run_state.json` so the next cycle can resume it without duplicating the external side effect.

### Cloud Environment Variables and Secrets

Authentication secrets and identifiers for cloud targets are configured through environment variables:

| Environment Variable | Purpose | Precedence & Constraints |
| :--- | :--- | :--- |
| `ORCHESTUNE_ROUTINE_TOKEN` | Claude Code Cloud Routine API authentication token | **Environment variable only** (strictly prohibited in configuration files for security) |
| `ORCHESTUNE_ROUTINE_ID` | Claude Code Cloud Routine ID | Environment variable > configuration file (`routine-id`) |
| `ORCHESTUNE_CODEX_CLOUD_ENV` | Codex Cloud environment ID | Environment variable > configuration file (`codex-cloud-env`) |

### CLI Arguments Migration Table

Non-routine options previously exposed via CLI flags have been migrated to configuration files or environment variables as follows. Passing removed CLI flags will result in an unrecognized argument error:

| Former CLI Flag | New Configuration Setting | Notes |
| :--- | :--- | :--- |
| (Former) `--parent-issue <int>` | `-p <int>` / `--parent-issue <int>` or branch inference | Retained on CLI (added `-p` shortcut; prohibited in TOML) |
| (Former) `--model <name>` | `[execution_profiles.<name>.<target>] model` | Configured per target inside profiles |
| (Former) `--reasoning-effort <effort>` | `[execution_profiles.<name>.<target>] reasoning_effort` | Configured per target inside profiles |
| (Former) `--reviewer-bot <bot>` | Config setting `reviewer-bot = "..."` | Centralized in config file |
| (Former) `--local-cmd <cmd>` | Config setting `local-cmd = "..."` | Centralized in config file |
| (Former) `--routine-id <id>` | `ORCHESTUNE_ROUTINE_ID` or config `routine-id` | Env var takes precedence |
| (Former) `--routine-token <token>` | `ORCHESTUNE_ROUTINE_TOKEN` | Env var only (prohibited in TOML) |
| (Former) `--codex-cloud-env <id>` | `ORCHESTUNE_CODEX_CLOUD_ENV` or config `codex-cloud-env` | Env var takes precedence |
| (Former) `--ci-command <cmd>` | Config setting `ci-command = "..."` | Centralized in config file |
| (Former) `--max-launches-per-window` | Config setting `max-launches-per-window` | Centralized in config file |
| (Former) `--window-seconds` | Config setting `window-seconds` | Centralized in config file |
| (Former) `--max-tokens-per-window` | Config setting `max-tokens-per-window` | Centralized in config file |
| (Former) `--max-tokens-per-task` | Config setting `max-tokens-per-task` | Centralized in config file |
| (Former) `--deviation-buffer-lines` | Config setting `deviation-buffer-lines` | Centralized in config file |
| (Former) `--max-recompute-retries` | Config setting `max-recompute-retries` | Centralized in config file |
| (Former) `--task-timeout-seconds` | Config setting `task-timeout-seconds` | Centralized in config file |
| (Former) `--max-task-reclaims` | Config setting `max-task-reclaims` | Centralized in config file |
| (Former) `--early-death-window-seconds` | Config setting `early-death-window-seconds` | Centralized in config file |
| (Former) `--max-early-death-retries` | Config setting `max-early-death-retries` | Centralized in config file |
| (Former) `--early-death-backoff-seconds` | Config setting `early-death-backoff-seconds` | Centralized in config file |
| (Former) `--zombie-gc` | Config setting `zombie-gc` | Centralized in config file |
| (Former) `--consistency-mode` | Config setting `consistency-mode` | Centralized in config file |
| (Former) `--consistency-repair-code` | Config setting `consistency-repair-code` | Centralized in config file |
| (Former) `--consistency-max-repair-passes` | Config setting `consistency-max-repair-passes` | Centralized in config file |
| (Former) `--run-state-path` | Config setting `run-state-path` | Centralized in config file |
| (Former) `--worktree-root` | Config setting `worktree-root` | Centralized in config file |
| (Former) `--log-dir` | Config setting `log-dir` | Centralized in config file |
| (Former) `--events-log-path` | Config setting `events-log-path` | Centralized in config file |
| (Former) `--not-needed-review-state-path` | Config setting `not-needed-review-state-path` | Centralized in config file |
| (Former) `--not-needed-review-timeout-seconds` | Config setting `not-needed-review-timeout-seconds` | Centralized in config file |
| (Former) `--allow-unsafe-agent-execution` | `--allow-unsafe-agent-execution` | Retained on CLI (prohibited in TOML) |

#### Example Config (`orchestune.toml`)
```toml
max-concurrent = 2
dispatch-target = "claude-cli"
reviewer-bot = "auto"
consistency-mode = "shadow"
consistency-repair-code = []
consistency-max-repair-passes = 1
run-state-path = "run_state.json"
default_execution_profile = "balanced"

[execution_profiles.balanced.claude-cli]
model = "sonnet"
reasoning_effort = "medium"

[execution_profiles.balanced.codex-cli]
model = "gpt-5.6-terra"
reasoning_effort = "medium"

[execution_profiles.deep-reasoning.claude-cli]
model = "opus"
reasoning_effort = "high"

[execution_profiles.deep-reasoning.codex-cli]
model = "gpt-5.6-sol"
reasoning_effort = "high"

[execution_profiles.deep-reasoning.cloud-routine]
model = "claude-opus-5"

[execution_profiles.fast-code.claude-cli]
model = "haiku"

[execution_profiles.fast-code.codex-cli]
model = "gpt-5.6-luna"
reasoning_effort = "medium"

[execution_profiles.complex-code.codex-cli]
model = "gpt-6.2-sol"
reasoning_effort = "high"
```

#### Example Config (`pyproject.toml`)
```toml
[tool.orchestune]
max-concurrent = 2
dispatch-target = "claude-cli"
reviewer-bot = "auto"
consistency-mode = "shadow"
consistency-repair-code = []
consistency-max-repair-passes = 1
run-state-path = "run_state.json"
default_execution_profile = "balanced"

[tool.orchestune.execution_profiles.balanced.claude-cli]
model = "sonnet"
reasoning_effort = "medium"

[tool.orchestune.execution_profiles.balanced.codex-cli]
model = "gpt-5.6-terra"
reasoning_effort = "medium"

[tool.orchestune.execution_profiles.deep-reasoning.claude-cli]
model = "opus"
reasoning_effort = "high"

[tool.orchestune.execution_profiles.deep-reasoning.codex-cli]
model = "gpt-5.6-sol"
reasoning_effort = "high"
```

> [!NOTE]
> Setting keys can be written in either kebab-case (e.g., `max-concurrent`) to match CLI options, or snake_case (e.g., `max_concurrent`) to match internal variables.
> If an option is explicitly specified as a command-line argument, it overrides the value in the configuration file.
> Unknown keys and invalid values stop startup with an error rather than falling back to defaults. Parent issue (`parent_issue`), unsafe execution bypass (`allow_unsafe_agent_execution`), routine tokens (`routine_token`), and top-level `model`/`reasoning_effort` are prohibited in configuration files. Boolean settings must be TOML booleans, paths and string settings must be strings, and integer settings must be TOML integers. `consistency-repair-code` must be a list of non-empty strings. `max-concurrent`, `max-launches-per-window`, `deviation-buffer-lines`, `max-recompute-retries`, `task-timeout-seconds`, `max-task-reclaims`, `early-death-window-seconds`, `max-early-death-retries`, `early-death-backoff-seconds`, `not-needed-review-timeout-seconds`, and `max-integration-timeout-retries` must be at least `0`; `window-seconds` and the five `integration-*-seconds` settings (plus `integration-timeout-backoff-seconds`) must be at least `1`, and `consistency-max-repair-passes` must be between `1` and `5`.
>
> In `[execution_profiles]` (or `[tool.orchestune.execution_profiles]`), define target-specific tables (`claude-cli`, `agy-cli`, `codex-cli`, `grok-cli`, `cloud-routine`, `codex-cloud`) under each profile name (e.g. `balanced`, `fast-code`, `complex-code`, `deep-reasoning`). Each target configuration accepts `model` (string) and `reasoning_effort` (`"low"` / `"medium"` / `"high"`). When defining the `execution_profiles` table, the entry corresponding to `default_execution_profile` (defaults to `"balanced"`) must be included.
>
> Recommended profile progression is `fast-code` → `balanced` (default) → `complex-code` → `deep-reasoning`. Use `complex-code` for Codex CLI tasks where the implementation approach is already decided but changes span multiple modules or require careful regression verification; use `deep-reasoning` when comparing design options or clarifying requirements. On existing installations, add the same `[execution_profiles.complex-code.codex-cli]` table (`model = "gpt-6.2-sol"`, `reasoning_effort = "high"`) to your local `orchestune.toml`. Select it by setting `execution_profile: complex-code` in the task metadata or passing `--profile complex-code` when dispatching to Codex CLI (for example, `orchestune-dispatch -p <N> --dispatch-target codex-cli --profile complex-code`). Because this example defines only `codex-cli`, add a corresponding `[execution_profiles.complex-code.<target>]` mapping before using it with other targets.

#### Reviewer per target (`[reviewer_by_target]`)

When exactly one of `claude` and `codex` is on PATH, unoverridden `auto` uses that reviewer for both child tasks and semantic review, and reports the change. With both or neither installed, cross-vendor defaults remain. Explicit providers and target overrides win independently; `local` without an override stays unresolved. The required child and semantic gates do not change. Local CLI detection does not prove the GitHub review workflow exists. `config init` suggests the sole vendor only when reviewer-bot is unset; existing values remain the defaults.

The "execution target → reviewer" mapping used by `reviewer-bot = "auto"` and `semantic-review-provider = "auto"` can be overridden with `[reviewer_by_target]`.

```toml
reviewer-bot = "auto"

[reviewer_by_target]
agy-cli    = "claude"
claude-cli = "codex"
grok-cli   = "codex"
```

- Only the listed targets change. Unlisted targets keep the defaults (`claude-cli` and `cloud-routine` → `codex`; `codex-cli`, `codex-cloud`, `agy-cli` and `grok-cli` → `claude`).
- A generic `local` target has no default, but `local = "claude"` resolves it.
- An explicit `reviewer-bot = "claude"` / `"codex"` or `semantic-review-provider = "claude"` / `"codex"` always wins over this table.
- Keys are execution target names written verbatim (`auto` is not allowed, and neither are respellings such as `grok_cli`). Values are `"claude"` or `"codex"`. A same-vendor pair (`claude-cli = "claude"`) is allowed.
- An invalid key or value is a configuration error at startup. The table may also be spelled `reviewer-by-target`, but not both at once.
- The configuration wizard does not ask about this table; write it by hand.

The first interactive review bot is chosen with this read-only command. It does not write to GitHub. Plain output is one of `claude`, `codex`, or `skip`. `--json` includes `target`, `reviewer`, `source`, and `config_source`. `--override` wins over config. Invalid config, or a target such as `local` that cannot be resolved, exits 1 and prints no guessed reviewer. An `--override` still prints that value. Later rounds inherit the reviewer on the posted trigger and do not switch because the config was reread.

```bash
orchestune reviewer resolve --target codex-cli
orchestune reviewer resolve --target grok-cli --override skip
orchestune reviewer resolve --target codex-cli --json
```

---

## 5. Integration & Auto-Rebase

The `orchestune-dispatch` command **handles both dispatching new tasks and integrating completed ones.**

### 4.1 The Common Integration Cycle

1. Once an agent completes a task, opens a pull request (PR), and the issue is labeled `status:done`, the dispatcher (Integrator) detects it.
2. The Integrator creates a temporary integration branch from the base branch (see below), merges the completed child branches into it one by one, and runs the local CI (`./scripts/local-ci.sh` by default).
3. If CI passes, it pushes the temporary integration branch to `origin` and creates (or reuses) an integration PR targeting the base branch.
4. Child issues that were included in the integration are labeled `integration:included`.

The required `--parent-issue` selects the parent branch and temporary integration branch:

| `--parent-issue` | Base branch | Temporary integration branch |
| :--- | :--- | :--- |
| `N` | `origin/parent/issue-{N}` | `integration/temp-parent-issue-{N}` |

### 4.2 Two-tier integration via a parent branch

Integration is two-tiered: "child branches → parent branch" and "parent branch → main".

1. **Child branches → parent branch (automatic)**: Child PRs are automatically integrated into the `parent/issue-{N}` branch. Once the integration PR passes CI it is auto-merged without waiting for human approval, and the corresponding child issues are closed automatically. The individual child PRs opened by agents therefore do not need to be merged by a human; they remain as a review record.
   - If the auto-merge fails (branch protection, permissions, and so on), a comment is posted on the affected issues and the merge is retried automatically on the next dispatch cycle.
2. **Parent branch → main (merged by a human)**: Once every child issue under the parent is closed, a final integration PR from `parent/issue-{N}` to `main` is prepared automatically. **Deciding whether to merge that final PR, and performing the merge, is always done by a human.** When the final PR's merge is detected, the parent issue is closed automatically.
   - Before preparing the final PR, Orchestune probes `origin/main` against `parent/issue-{N}` using a dry merge-tree check. If merge conflicts are detected, Orchestune halts final PR creation and acceptance review, posts a conflict notification listing the conflicting files to the parent issue, and reports `final_pr_conflict`. Once the conflicts are resolved by merging `main` into the parent branch, the resolution is detected and final PR creation resumes automatically.

### 4.3 Auto-Rebase

Downstream dependent task branches are rebased automatically depending on the state of the tasks they depend on. The rebase target is **the branch of the dependency whose PR has already passed CI** (stacking), not "the latest main". No auto-rebase happens when the dependency cannot be narrowed down to a single branch, or when the dependency has not passed CI yet.

### 4.4 Issue ↔ PR link notices

GitHub's `Closes #N` auto-linking and the "Development" sidebar on an issue only work when the PR targets the default branch (`main`). Under the parent-branch workflow that leaves a child issue with no visible trace of the PR that implemented it, so Orchestune fills the gap with comments:

1. **When a PR is opened**: once the dispatcher sees an open PR, it posts a "PR #XXX has been opened" notice on the corresponding child issue. The target issue is resolved both from the PR's `Closes #N` references and from the head branch name (`task/issue-{N}-{subtask_id}`), so PRs opened by the agent itself are announced through the same path. A notice is posted **only when the PR's base is exactly that issue's own parent branch** (`parent/issue-{parent_issue_number}`), so a PR targeting a different parent branch that merely references the issue is ignored. The PR's head must also live in the upstream repository: PRs from forks, and any PR whose head origin cannot be confirmed, are skipped so that a third party cannot post an authoritative-looking notice on someone else's issue.
2. **When a PR is merged**: when the Integrator merges the integration PR into the parent branch and closes the child issue, it posts a "PR #XXX has been merged into the parent branch" completion notice *just before* closing. The notice is deliberately not folded into the closing comment: if only the close fails, the retry on the next cycle can no longer recover the integration PR number, and the link would be lost for good.

Both comments embed a `<!-- orchestune:pr-link:{created|merged}:{pr_number} -->` marker. Orchestune verifies not only the marker string itself, but also that its author is trusted — either matching the runner's self identity (via `GET /user`) or holding repository collaborator permissions (`triage`, `push`, `maintain`, or `admin`) ([Issue #686](https://github.com/Saltmu/orchestune/issues/686)).
If a candidate marker originates from an untrusted third party, if author/permission verification cannot be resolved due to API failures (`UNKNOWN`), or if posting the notice comment fails, issue closing is safely deferred to the next cycle (fallback inclusion in the closing comment has been removed). Because the integration PR number is durably stored in the integration receipt, subsequent retry cycles safely recover the link before closing.

---

<a id="45-child-review-evidence-gate"></a>
### 4.5 Child review-evidence gate and Layer-2 semantic review gate

Orchestune uses a two-tier review gate architecture for integrating child tasks into the parent branch (`parent/issue-{N}`):

- **Layer 1 (Child review-evidence gate)**: Before the Integrator builds an integration temporary branch, it verifies that every merged child has passing review evidence (`verdict=pass`, matching HEAD SHA) (default: `required`).
- **Layer 2 (Integration-PR semantic review gate)**: Advances a multi-round review and fix loop (review acquisition → judgment & fix job → promotion with claim → local CI → re-review) on multi-task integration PRs (default: `required`). When only a single child task is being merged and passed Layer 1, the single-task Fast-Path (`fast_path_passed`) bypasses Layer-2 review and integrates immediately (can be forced with `--force-integration-review`). For full architectural details, see [architecture/integration.md](architecture/integration.md).
  > [!NOTE]
  > Under `semantic_review_mode = "required"`, Integrator Layer-2 gating applies across all dispatch targets (cloud and local) and environment settings. The Runner advances the Layer-2 review/fix loop, and the Integrator blocks parent branch finalization until Layer-2 review completes (`passed` or `skipped_by_human`).

**Stale-read gate (`stale-read-gate`)**

For tasks under the same parent Issue, this gate compares evidence frozen at completion with parent changes in the forward, same-attempt, and reverse directions. `candidate_stale` means a path/content intersection that needs review; it does not assert a semantic defect. Candidates go through the existing Layer-2 review. `advisory` (the default) reports candidates, coverage gaps, and degraded conditions. `off` skips detection. `required` is allowed only when `semantic-review-mode = "required"` and review is enabled. It blocks parent updates when inputs are unknown or coverage is partial, and until every candidate is judged against the same head and report digest. Read evidence does not replace CI, child-PR review, or Layer-2 review.

#### Submitting read evidence

Use the `input_base_sha` from the `orchestune-read-checkpoint` recorded when the task starts, and create a JSON artifact for the reviewed HEAD being completed. The read set is the union of `declared_reads` and `observations`. `--read-evidence` is valid only with `done`. Completion rejects evidence whose repository, Issue, claim, checkpoint, snapshot objects, or `head_sha` do not match the current claim and reviewed HEAD. `source` distinguishes `adapter_observed` (tool-observed reads), `agent_reported` (self-reported), `declared_only`, and `unavailable`; these have different guarantees. If reads may be missing, including reads from untracked content, set `coverage` to `partial` or `unavailable`.

```json
{
  "schema": "read-evidence-v1",
  "version": 1,
  "repository": "owner/repo",
  "issue_number": 123,
  "claim_id": "claim-abc123",
  "input_base_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "head_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "declared_reads": ["src/registry.py"],
  "observations": [
    {
      "path": "src/registry.py",
      "snapshot_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "presence": "present",
      "blob_oid": "cccccccccccccccccccccccccccccccccccccccc",
      "file_mode": "100644",
      "source": "adapter_observed"
    }
  ],
  "source": "adapter_observed",
  "coverage": "complete"
}
```

`digest` is optional; the CLI computes it from the payload. If supplied, it must match the SHA-256 of the canonical payload. Example:

```bash
orchestune complete --apply --issue 123 --pr 456 --result done --reviewer codex \
  --review-reply .orchestune/tmp/task-123/review-reply.md \
  --read-evidence .orchestune/tmp/task-123/read-evidence.json
```

**Local CLI and Subagent Review Backends (`review-backend`)**

When GitHub App review is unavailable or `review-backend` is set to `"local-cli"`, `"subagent"`, or `"auto"` (falling back on `wait_for_review.py` Exit 20 or Exit 21; fallback is prohibited on Exit 2, 11, 12, or 30), run the review locally and pass `--local-review-evidence` to `orchestune complete`:

- **Local CLI (`local-cli`)**:
  ```bash
  orchestune review local --pr 456 --reviewer codex --output .orchestune/tmp/task-123/local-review-evidence.json
  ```
- **Subagent (`subagent`)**:
  ```bash
  orchestune review record-subagent --pr 456 --input .orchestune/tmp/task-123/subagent-review-input.json \
    --output .orchestune/tmp/task-123/local-review-evidence.json --reviewer subagent --expected-head <head_sha>
  ```
  (The input JSON must include `reviewed_head_sha`, or `--expected-head <head_sha>` must be supplied.)
- **Completion with local review evidence** (`--reviewer` must match the reviewer recorded in the evidence, e.g. `codex` for `local-cli` or `subagent` for `subagent`):
  ```bash
  orchestune complete --apply --issue 123 --pr 456 --result done --reviewer <codex|subagent> \
    --review-reply .orchestune/tmp/task-123/review-reply.md \
    --local-review-evidence .orchestune/tmp/task-123/local-review-evidence.json
  ```

Both `orchestune review local` and `orchestune review record-subagent` bind `reviewed_head_sha` and `diff_digest` to the PR HEAD in the local JSON artifact. If a fix commit advances HEAD, re-run the review and regenerate the evidence before calling `orchestune complete`.

After a rebase or push changes the HEAD, do not rebind old evidence: review the new HEAD and regenerate evidence for it. When the gate reports `unknown`, inspect the checkpoint, Issue Outcome, snapshot, and corresponding Git objects. Before enabling `required` on an existing parent, verify that snapshots can be rebuilt from receipts and Outcomes for integrated children. Keep the mode at `advisory` while history is incomplete; never treat `unknown` as no reads.

**Two levels of explicit human skip**

1. **Entire run skip**: Specifying `--semantic-review-mode off` (or config key `semantic-review-mode = "off"`, env var `ORCHESTUNE_SEMANTIC_REVIEW_MODE=off`) skips Layer-2 review for all integration PRs in the run.
2. **Per-attempt human override**: On an integration PR in `status:blocked-human-review` or `escalated` state, a collaborator can post an override comment with a valid JSON payload (`<!-- orchestune:semantic-review-override:v1 {"attempt_id": "<attempt_id>", "head_sha": "<head_sha>", "reason": "..."} -->`) to transition the attempt to `skipped_by_human` and safely resume integration.

**Layer-1 actor responsibilities**

| Actor | Responsibility |
| :--- | :--- |
| Development skill (review loop, Step 11) | In interactive mode, runs `orchestune reviewer resolve` right after the start request (before claim) and records the printed reviewer; after the PR is created, runs the review on the child PR with that recorded value. Later rounds inherit the posted trigger and do not switch because config was reread. Records an LLM judgment (`adopt` / `decline` / `already_addressed` / `needs_information` / `duplicate`) for every finding in a judgment table. |
| `orchestune complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <file>` | Re-acquires the PR's review state and checks that the table covers every current finding, that none is `unresolved`, that a `needs_information` or required (`adopt`) `deferred` row appears only in the final round (round >= `MAX_REVIEW_ROUNDS`, 5) and whose `evidence` names an OPEN follow-up Issue of this repository (never a PR, a closed Issue, another repository or the task itself; a lookup failure is `evidence_missing`), counted as `required_deferred`, and that the review target SHA equals the PR head and the local HEAD. It saves `verdict`, `reviewed_head_sha` and the judgment digest in the done Outcome Record. On any mismatch it rejects the completion (`review_evidence_invalid`, `review_head_mismatch` or `evidence_missing`) and posts nothing. `skip` is recorded as `verdict=skipped`, never as a pass. |
| Integrator | Only verifies the saved evidence; it never runs a review. |

**Pass condition (per child)**: the child Issue's latest Outcome Record has `result=done` and `verdict=pass`, and both its `head_sha` and `reviewed_head_sha` equal the commit SHA about to be merged. A rebase or push after the review changes that SHA, so it must be reviewed again.

**When the gate stops the integration**: the parent branch is not updated, no child Issue is closed, no child branch is deleted, and the **parent Issue** moves to `status:blocked-human-review` with one comment (marker `<!-- orchestune:child-review-gate digest=… -->`) listing each child and its reason. The same failure set is not commented again on later cycles; the label is only restored if it is missing. The gate is re-evaluated on every integration cycle, so once the evidence is fixed the same integration proceeds. The gate does not remove the parent's `status:blocked-human-review` itself (see [status-labels.md](status-labels.md)).

| Reason | Meaning | How to resume |
| :--- | :--- | :--- |
| `legacy` | The Outcome has no review evidence (it was recorded before the gate existed) | See “Resuming” below |
| `skipped` | The review was explicitly skipped | See “Resuming” below |
| `not_pass` | `verdict` is not `pass`, or `result` is not `done` | Resolve the findings so the review passes, then see “Resuming” |
| `sha_mismatch` | The child head moved after `complete` (rebase or push) | Review the new head, then see “Resuming” |
| `absent` | The child Issue has no Outcome Record | Run `orchestune complete` for the child |
| `lookup_unknown` | Reading the child Issue's comments failed (e.g. API error) | Re-run dispatch; no action on the child |
| `integration_evidence_missing` | The integration proof or the child mapping is missing | Restore the integration evidence and re-run |

**Resuming**

- **Before the completion is handed off** (`complete` was rejected, so nothing was posted): fix the cause (review the current head again, complete the judgment table), then re-run `orchestune complete`. The evidence is then recorded and the next cycle integrates the child.
- **After a completion was already handed off with insufficient evidence** (`legacy`, `skipped`, `not_pass`, `sha_mismatch`): re-running `complete` in the same claim cannot add or replace evidence. The same request only replays the stored result, and a request with different review arguments is rejected with `request_fingerprint_mismatch`. Resume by explicitly turning the gate off (below) for the run that must proceed. This verifies nothing for **every** child in that run, so use it only for children you accept without review evidence.
- **Clearing the parent label (both paths)**: the gate never removes the parent Issue's `status:blocked-human-review`, so remove it yourself once the evidence is corrected or accepted. Doing so before the re-run is safe: if the gate stops the integration again, it restores the label without posting the same comment twice. Otherwise remove it after the integration succeeds, before the parent Issue is closed.

**Settings**: `--child-review-gate {required,off}`, the `child-review-gate` configuration key and `ORCHESTUNE_CHILD_REVIEW_GATE`; the default is `required`. `off` skips the verification for all children in the run and prints a warning. It is an explicit opt-out, never selected automatically.

**Migration**: Outcome Records posted before this gate have no review evidence and stop as `legacy`. During the migration period either (a) set `off` explicitly until the in-flight children are integrated, or (b) accept the stop and, for children that have not yet been handed off, review on the child PR and run `orchestune complete` again; for children already handed off, use (a). Return to `required` once the legacy children are integrated.

**Layer-2 gate migration and considerations**: Layer-2 semantic review defaults to `required`. In repositories without semantic review bots or workflows configured, multi-task integration PRs will escalate with `review_not_acknowledged`. In such environments, configure `--semantic-review-mode advisory` or `--semantic-review-mode off`. Integration PRs are verified using the repository's `ci-command` (local CI), and fixed outputs are promoted safely via temporary branches (`integration/semantic-fix/*`). Token budget management is out of scope for this layer.

#### Unresponsive Layer-2 reviewers (#1436)

- **Which reviewer is asked**: `semantic-review-provider = "claude"` or `"codex"` names it explicitly. With `"auto"` it uses the sole review CLI on PATH when exactly one is installed; otherwise it follows the dispatch target across vendors (`claude-cli` and `cloud-routine` → `codex`; `codex-cli`, `codex-cloud`, `agy-cli` and `grok-cli` → `claude`; a generic `local` target cannot be resolved unless `[reviewer_by_target]` lists it). The same `[reviewer_by_target]` overrides apply as for `reviewer-bot = "auto"`. An `issue_comment` workflow always runs from the **default branch**, so a reviewer whose workflow or App is not enabled there never answers.
- **Early stop**: when the reviewer shows no activity for `semantic-review-ack-timeout-seconds` after the request, the attempt stops as `review_not_acknowledged` instead of waiting for `semantic-review-timeout-seconds`. The notice on the PR and the parent Issue names the attempt, head, round, reviewer and how it was chosen, the request comment, the elapsed time and the deadlines, and the commands to resume. It is posted once per attempt and reason.
- **`orchestune review`** (`--pr` is an integration PR):
  - `orchestune review status --pr <PR> [--json]` is read-only and shows the same facts at any time.
  - `orchestune review retry --pr <PR> --reason "<why>"` resumes an escalated attempt and asks the reviewer again; `orchestune review override --pr <PR> --reason "<why>"` skips the gate for this head. Both only **preview** the marker unless `--apply` is given, and `--apply` posts it once. They refuse an empty reason, an actor who is not a person with write access, a moved head, an invalidated or finished attempt, several open attempts and unreadable state; the checks run again right before posting. An override is always a person's decision and is never used automatically.
- **Opt-in retry**: with `semantic-review-auto-retry = true`, a request nobody acknowledged is repeated once after `semantic-review-retry-backoff-seconds`; the repeat gets its own ack window and then stops the same way. The budget is the number of requests already on the PR for that round and head, so restarts and concurrent runners never repeat it. Switching to another bot automatically is not supported; set `semantic-review-provider` and use `retry`.

#### Invalidated Layer-2 attempts (#1440)

When the parent branch moves or the child set changes, the runner saves the old attempt as `invalidated`; it is never reused. The post-cycle then retires it, one resumable step at a time (the `cleanup` list of the semantic review report; preview only reports the plan):

1. **Notice**: one comment on the old PR names the attempt, the reason, the base it was built on, the current parent tip and its head, and says the PR is out of scope for review and merge. It states whether a successor exists; it never guesses a PR number.
2. **Close**: the PR is closed (REST, idempotent and read back). A merged PR stops all destructive cleanup. A closed PR is never reopened.
3. **Successor**: once exactly one live replacement attempt exists on the same parent, one separate comment on the old PR names it. It is added even after the old PR was closed and its branch removed, and never twice. With several candidates nothing is announced.
4. **Branch**: `integration/temp-parent-issue-<N>-<id>` is deleted with a lease on the head recorded in the trusted `invalidated` state. The branch must be this attempt's own (name derived from the attempt id and matching the trusted state), from this repository, with a closed PR and no other open PR on it. A moved tip, a fork or an untrusted state keeps the branch.

Every step is derived again each cycle from the notice comment, the PR state and the remote branch, so an interruption anywhere resumes at the first missing step, and a PR a person already closed has its leftover branch collected. Old fix jobs must have stopped (polled) first, and writes happen under the semantic claim. A step that fails is reported as `failed` (the post-cycle phase warns) and retried next cycle; it does not stop the next attempt from being created, and it does not change the review result. Statuses: `cleaned`, `planned`, `pending` (claim held, job running, close not confirmed), `blocked` (merged, moved tip, shared branch), `failed`.

#### Final acceptance review (advisory)

The default `final-acceptance-review = "advisory"` requests one review per final PR/head SHA after all direct children close. It embeds parent and child acceptance sections, the same child PR/review summaries used in the final PR table, and the CI results of that exact head. The reviewer is selected from `semantic-review-provider` and the resolved dispatch target. This is independent of Layer 1/2 modes, the legacy semantic environment switch and Fast-Path, and always posts a PR comment even with `semantic-review-trigger = "dispatch-target"`.

Use `--final-acceptance-review {advisory,off}`, `final-acceptance-review` (or underscore spelling) in `orchestune.toml`'s top level / `pyproject.toml`'s `[tool.orchestune]`, or `ORCHESTUNE_FINAL_ACCEPTANCE_REVIEW`. Precedence is CLI > TOML > environment > default advisory. Invalid TOML/environment values are rejected even when shadowed. `off` or an unresolved reviewer skips posting.

Posting waits for the head's CI, but only by deferring: while any check of the head SHA is unfinished (`waiting_for_ci` / `ci_pending`, with the unfinished names in `pending_checks`) or the head has no checks yet (`waiting_for_ci` / `no_checks`), nothing is posted and the next Dispatcher cycle re-evaluates; no cycle blocks. A failed or unreadable check listing (including an incomplete `total_count`) reports `indeterminate / ci_status_unavailable` and also posts nothing. Once every check has finished, the request is posted whatever the conclusions: a failed check is embedded as evidence, because the review is advisory. The CI section lists each check's name, kind (`check_run` / `status`), conclusion and URL in a deterministic order; names and conclusions are escaped and only plain `https://` URLs are kept. The request asks the reviewer to cite these results rather than to run tests in its sandbox. A repository with no CI never gets a request; set `final-acceptance-review = "off"` there. A check created after the others finish (for example CodeQL's aggregate check) may be missing from the embedded list, and re-running CI after posting does not trigger a new request for the same head.

Orchestune never waits for this result, parses a verdict, launches fixes, changes labels or gates merge/close. Humans review and merge the final PR; existing parent-close checks remain authoritative. The nested `final_acceptance_review` report records `posted`, `already_requested`, `waiting_for_ci`, `skipped_off`, `reviewer_unresolved`, `not_applicable`, `indeterminate` or `failed`, with a reason and available PR/head/comment identifiers. Direct dry-run calls report `skipped_dry_run`; dispatch preview skips all postcycle work.

Extraction selects level 2–4 ATX headings containing “受け入れ” or case-insensitive “Acceptance”, through the next same/higher heading. Code, quoted and list headings are ignored; multiple, missing and empty sections are handled explicitly. The finished comment has a 60,000 UTF-8 byte budget. Parent conditions, the CI results and all child identities/summaries are preserved; child criteria are truncated in issue-number order with omission notices and source references. Mandatory content exceeding the budget produces `indeterminate / payload_budget_exceeded` without posting. Missing or omitted data cannot establish acceptance.

An existing marker is honoured before CI is read (`already_requested`). Deduplication reads every comment page and uses the existing `TrustContext` author policy for the dedicated `final-acceptance-review:v1` marker. Unknown authorship, failed reads, stale tables and changed heads defer posting. An ambiguous POST is checked against all comments next cycle, without immediate resend. New heads permit new requests; changing criteria/settings/reviewer alone does not. Use one writer per parent: postcycle runs outside `run_state_lock`, so this is not a distributed exactly-once lock. Deleting a marker removes its deduplication evidence.

Posting does not guarantee bot execution. Current `claude.yml` accepts bot actors only as `claude[bot]` with the ordinary review-trigger marker, which this feature omits; even Claude-authored acceptance requests do not start it. Human-authored mentions can trigger it. Actions `GITHUB_TOKEN` comments also cannot trigger another ordinary workflow. Configure a working reviewer/posting identity or use `off`; changing bot policy requires separate work.

### 4.6 Bounded integration execution and timeout recovery

Dependency preparation (`uv sync`), the CI command and the whole integration cycle of one parent Issue are bounded (#820). The seven `integration-*` / `max-integration-timeout-retries` settings are listed in [the configuration table](#configuration-file-orchestunetoml-for-detailed-settings); there is no CLI flag or environment variable for them, and `0` never means "unlimited".

**One cycle, in order**: take the parent execution lock (`worktrees/.locks/integration-parent-issue-<N>-execution.lock`, held until the result is recorded) → merge a child into the temporary branch → write a `reserved` event on the parent Issue and read it back → run dependency preparation and CI once each → on a timeout stop the whole process tree, roll back to the pre-merge SHA, confirm `HEAD`, and record a `finished` event. The cycle deadline is one monotonic reading taken when the parent's cycle starts; every stage waits for `min(stage limit, remaining cycle time)`, and nothing new starts after the deadline. Stopping, draining output, rolling back and recording share the single `integration-cleanup-timeout-seconds` budget.

| Status | Meaning | What happens next |
| :--- | :--- | :--- |
| `execution_timed_out` | A stage timed out (or the deadline passed); the stop and the rollback are **confirmed**. | Nothing is pushed, included, closed or deleted, and the child Issues stay `status:done` (they are **not** re-queued). The next cycle after the back-off (`integration-timeout-backoff-seconds`, then twice that) retries automatically, up to `max-integration-timeout-retries`. |
| `execution_retry_exhausted` | The last allowed attempt timed out (the third by default). | A `terminal` event is saved and the **parent Issue** goes to `status:blocked-human-review`. No further CI starts, even if labelling failed; only the label and notice are retried. |
| `execution_cleanup_failed` | A stop, the rollback, the `HEAD` check or the cleanup budget could not be confirmed. | The worktree and diagnostics are **held** (never reused, deleted or collected), no new CI starts, and the parent goes to human review. |
| `execution_indeterminate` | A push/PR write timed out with an unknown result, the history could not be read or is inconsistent, a reservation or result could not be confirmed, or an earlier attempt has no recorded result. | Nothing is guessed, retried or rolled back remotely; a write whose result is unknown is held for reconciliation. |

An ordinary non-zero CI exit or start failure is **not** a timeout: it keeps the existing behaviour (the child is re-queued with the CI output) and neither adds to nor clears the timeout count. A confirmed normal success closes the current generation and resets the count. The count is bound to the parent Issue and its generation, not to the run id, the task set, the CI command or the settings, so a new runner or a lowered limit cannot erase it. The final report and the Dispatcher result show each failure's cause, target, stage, configured and effective limits, attempt, next retry time, stop/rollback/write confirmations and the output tail; the Dispatcher retries only `execution_timed_out` and reports the other three as human-review warnings.

**Releasing a hold or a terminal state (operator procedure)**

1. Confirm that no CI process of that run is still running, and inspect the held worktree (`worktrees/integration-temp-*`) and the remote refs (`parent/issue-<N>`, `integration/temp-*`). A write whose result was unknown must be reconciled against the real refs and the existing integration evidence first.
2. Post one **reset** comment on the **parent Issue** (as the executing identity or a user with `write`/`maintain`/`admin`). `generation` is the current generation plus one; `references` names the terminal or unconfirmed `attempt_id` found in the earlier event comments, or `local-hold:<hold file name without .json>` for a hold that has no GitHub attempt behind it:

<!-- orchestune:integration-execution:v1 -->
```json
{
  "parent_issue_number": 123,
  "generation": 2,
  "attempt_id": "reset-2026-01-01-ops",
  "event": "reset",
  "targets": [],
  "executed_at": "2026-01-01T00:00:00Z",
  "reason": "Processes, worktree and remote refs verified by <operator>",
  "references": "<attempt_id of the terminal or unconfirmed attempt, or local-hold:<hold file name without .json>>"
}
```

3. Remove the worktree and its hold record (`worktrees/.holds/<key>.json`) yourself. A hold blocks new CI for its parent until a reset opens a newer generation, and it is never collected automatically.

Removing `status:blocked-human-review` alone does **not** reset anything, because the count lives in the event comments, not in a label.

**Guarantees and limits.** Waiting is bounded and a confirmed stop is required before a timeout is retried: on Linux/macOS the command runs in its own session/process group (`SIGTERM`, at most 5 s of grace, then `SIGKILL`); on Windows it is created suspended, assigned to a kill-on-close Job Object and then resumed, and if the Job assignment fails the command is not run. Output is read concurrently into bounded tails and draining uses the same cleanup budget. Auxiliary `git`/`gh` calls are bounded by their direct child's timeout only; a hook, SSH or credential-helper descendant of a scoped `git` command is not owned or stopped. Not covered: the operating system's process-creation API and uninterruptible kernel I/O (a strict wall-clock limit is not promised), a POSIX daemon that deliberately leaves the process group, concurrent applies against one parent from different hosts (GitHub comments have no atomic compare-and-swap, so a detected conflict stops), and the worker's `task-timeout-seconds`, which is a separate budget and does not bound the Integrator. The first version of this support is verified on Linux and Windows by the CI matrix; macOS shares the POSIX implementation.

## 6. Replacing an unstarted decomposition generation (`orchestune replan`)

`orchestune provision` is for the initial creation of a plan's Issues. When a
parent Issue's requirements remain valid but its unstarted decomposition is
stale, use `orchestune replan` to replace that generation while retaining the
old Issues as history. Preview is always read-only:

```bash
orchestune replan --plan decomposition_plan.md --parent-issue 123
```

The preview lists `create`/`reuse` targets for the new generation and
`retire`, `manual-review`, `conflict`, or `no-op` targets for the old one, and
prints a snapshot-bound token. Apply only the exact fresh token:

```bash
orchestune replan --plan decomposition_plan.md --parent-issue 123 \
  --apply --confirm-preview replan-preview-v1:sha256:<token>
```

An in-progress, done, closed, conflicting, or merged-result Issue is never
automatically replaced. Apply verifies before its first write that the parent
Issue body carrying the new plan stays within GitHub's 65,536 character body
limit, and stops with exit code `3` without creating Issues, changing
relationships, or retiring the old generation when it would not. A partial
failure requires a new preview and token;
re-running a completed replacement makes no GitHub mutations. Exit codes are
`0` (safe preview/success), `2` (configuration), `3` (missing or invalid
approval), `4` (partial application), `5` (already-active no-op), and `6`
(preview contains conflicts or manual-review targets).

---

## 7. Claiming a Task and Preparing a Worktree (`orchestune claim`)

To begin work on a provisioned subtask issue, use the `orchestune claim` command. It safely validates prerequisites (such as dependency completion), fetches the base branch, prepares an isolated task worktree, records the active state in the local ledger, and updates the task issue's status labels in a single atomic flow.

```bash
# Claim a task by specifying its issue number
orchestune claim --apply 123
```

The pre-claim fetch avoids updating `FETCH_HEAD`, but still needs write access to the Git metadata for refs and downloaded objects. If it fails, inspect the reported Git error; for permission or read-only errors, check the checkout and shared Git directory (`git rev-parse --git-dir --git-common-dir`). Retry the original claim command in an environment authorized to write the Git metadata. Worktree creation also requires Git metadata write access, so a standalone successful fetch does not guarantee the claim can complete.

Upon success, the command prints the issue number, claim ID, branch name, prepared worktree path, and base reference, and exits with code `0`. Navigate to the prepared worktree path (`cd <worktree_path>`) and start development.

### Major Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--apply` | disabled | Claim the task, prepare the worktree and update state. |
| `--resume <claim_id>` | none | Resumes an interrupted claim using its expected generation and verified local worktree. |
| `--adopt-pr <number>` | none | Claims a verified orphaned PR or a PR named by a duplicate-pr notice from `status:blocked-human-review`; cannot be combined with `--resume` or `--amend-footprint`. |
| `--amend-footprint` | disabled | Widens the held claim's file reservation. Cannot be combined with `--resume`. See below. |
| `--add-path <path>` | none | Path to add to the held claim's file reservation (repeatable; requires `--amend-footprint`). |
| `--state <path>` | `run_state.json` | Path to the run-state ledger file. |
| `--timeout <seconds>` | none | Timeout in seconds for acquiring the run-state lock. |

### Recovering an orphaned PR

When a worker exits without completing its claim, GC may report `completed_orphaned_pr`. To adopt the existing PR without requeueing the issue, run from the primary checkout:

```bash
orchestune claim <issue> --adopt-pr <pr>
orchestune claim --apply <issue> --adopt-pr <pr>
cd <reported-worktree>
./scripts/local-ci.sh
orchestune complete --apply --issue <issue> --pr <pr> --result done --reviewer <bot> --review-reply <file>
```

The claim requires the latest trusted notice to match the current PR number and HEAD, plus a unique open same-repository PR, canonical head branch, parent base, and matching remote HEAD. An `orphaned-pr` notice requires a unique receipt for the old execution and proof that it stopped. A `duplicate-pr` notice without a corresponding orphan receipt can proceed through the normal admission gates, including checks for conflicting claims and unfinished completions. If an orphan receipt remains, it receives the same strict validation and stop check as an `orphaned-pr` adoption. Before adopting a receiptless duplicate notice, an operator must confirm that the old execution has stopped and ownership is clear; the ledger cannot prove that no unrecorded execution is running. Missing or ambiguous evidence, another claim, an unfinished completion, a fork, or a changed HEAD causes rejection. The adopted PR number and HEAD are bound to the claim; a later HEAD change prevents completion. The normal local CI and review evidence gates still apply. Manual merging bypasses the Layer-1 gate.

Newer mismatched notices, untrusted authors, or markers that do not match the PR and HEAD cause adoption to be rejected.

### Failure Handling

If a claim cannot proceed due to unmet dependencies, conflicts, or environmental errors, the command exits with a non-zero exit code and outputs the failure reason along with recommended next actions to stderr. Follow the diagnostic instructions to resolve conflicts or resume an interrupted claim using `--resume`. If already working inside the claimed task worktree, running claim again is not needed.

When a claimed child task references a `parent/issue-<N>` base branch that does not yet exist, claim checks whether the parent is an EPIC issue and automatically creates `parent/issue-<N>` from `main` on origin before creating the worktree. If the parent issue is not an EPIC or branch creation fails, claim stops with `base_resolution_failed` without persisting reservations or altering labels. Furthermore, if `git worktree add` fails during a new claim and no worktree directory was created on disk, the initial reservation is discarded immediately so that the issue can be retried directly without requiring `--resume`.

When re-running `orchestune claim <N>` for an issue you already hold, it fails with `existing_claim_unrecovered` and prints the worktree path, the `--resume` command, and the `--amend-footprint` command as next actions.

When GitHub GraphQL is unavailable (for example, Claude Code cloud sessions answer it with HTTP 403, and older `gh` releases reject the `parent`/`blockedBy` fields), claim reads and updates the issue through the REST API (`gh api`) instead: issue body, state, labels, native parent and blocked-by dependencies, and the repository name. Dependencies are accepted only when the REST API reports their total and the listed dependencies match it; otherwise claim stops with `forge_unavailable` (exit code `35`) rather than treating the issue as having no dependencies. Other unexpected errors still report `generic_error` without details, plus the exception class as `error_type=`. `orchestune complete` likewise reads the pull request evidence (head, base, state, merge commit, changed files and CI checks) through REST. The REST API reports neither closing-issue references nor the review decision, so the review decision is not recorded. Completing with an already merged pull request instead checks the claimed Issue's timeline for proof that the merge closed it: a closing keyword in the pull request body (such as `Closes #N`, in the same-repository `#N` form) names the Issue, GitHub cross-referenced the pull request on the Issue, the merger closed the Issue right at the merge, and it was not reopened afterwards. Without that proof (for example a link made only in the sidebar, a pull request into a non-default branch, or an Issue closed by hand well after the merge) completion is rejected; complete where GitHub GraphQL is available. The REST `closed` event does not say what closed the Issue, so a manual close by the merger right at the merge cannot be told apart from the automatic one.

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
orchestune claim <N> --amend-footprint  # preview
orchestune claim --apply <N> --amend-footprint
# Or explicitly specify paths to add:
orchestune claim --apply <N> --amend-footprint --add-path path/to/file.py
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

With `--output-file`, Exit 20/21 replace the file with this run's diagnostic: `acquisition_status: unavailable`, `reason_code` (`review_timeout` / `review_stalled`), `exit_code`, repository, PR, reviewer, round, trigger ID and time, requested HEAD, a fresh `current_head_sha` (null when the lookup fails, never the requested HEAD) and `wait_diagnostics` (elapsed time, timeout and grace settings, the last current-round tracker's ID, status, update time and body SHA-256, and bot items observed since the trigger as provenance only). `reviewed_head_sha` and `review_target_sha` are null, so the record is never review evidence for `orchestune complete`. Sections are `complete` only when the last poll fetched them. If the file cannot be written, the command exits 2 and removes the old file instead of leaving an earlier success in place.

Recovery uses the same single waiting path:

1. Read the exit code, the diagnostic JSON and its trigger/HEAD.
2. Exit 20: resume once with `--no-post --round <n>` for the same reviewer; from Round 2 passing the round's `--body-file` is optional (the resume validates the already-posted table; if passed, it must match). A resume never posts or opens a round.
3. Exit 21: check the tracker's last progress and, when visible, the related workflow run/job. Codex's internal job is not visible: record it as unknown rather than assuming a GitHub Actions run exists. Then resume as in step 2.
4. Exit 30: re-fetch with `--no-post`; the tracker table is not a review result.
5. Change reviewers only when a human explicitly chooses it, with `--switch-reviewer` (verified replacement or the next round). Switching is not an automatic recovery default. If Claude does not start, check the workflow actor, `allowed_bots`, trigger marker and job conclusion instead of reposting.
6. If bounded resumes still fail, stop with `orchestune complete --apply --issue <N> --result blocked --reason review-timeout` (or `review-stalled`). A timeout is never a pass or a skip.

Keep the wait to a single `wait_for_review.py` process. Never monitor a background wait with a polling loop or use `pgrep -f` / `pkill -f` (which self-matches the caller's command line and causes an infinite loop or terminates the shell). When a tool call yields, use the same session/task ID for continuation notifications rather than launching a new process. If tool execution limits can be configured, add margin beyond `--timeout` for polling (30 s per `gh` call) and the final HEAD lookup (30 s) to prevent abrupt termination. Resume with `--no-post --round <n>` only after confirming the original wait process has terminated; never rely on internal posting controls as authorization for concurrent wait processes.

### Participating Pull Workers (`orchestune claim --next` and `orchestune-worker`)

To participate as an execution worker from a separate machine, clone, or interactive session, use `orchestune claim --next` to pull the next eligible task. This enables a Push / Pull hybrid workflow where a single owner runs the control/integration plane while task execution is distributed across multiple machines.

```bash
# Preview eligible candidates and skip reasons without mutating state or leases
orchestune claim --next -p <parent_issue_number> --json

# Claim the next eligible task, acquire its remote CAS lease, and prepare the worktree
orchestune claim --next -p <parent_issue_number> --apply --json
```

Key exit codes:

- `0`: Claim succeeded (`issue_number`, `claim_id`, `branch`, `worktree_path`, and `base_ref` are returned). Move into `worktree_path` to run implementation, CI, PR creation, and review, then run `orchestune complete --apply` to post the Outcome Record and release the remote lease.
- `23` (`NO_ELIGIBLE_TASK`): Normal exit when no task is currently eligible due to dependencies, 3-layer distributed Footprint conflicts, or active remote leases (see `skips` in the JSON output).
- `24` (`REMOTE_LEASE_CONFLICT`): Safe stop when another worker won the remote CAS lease race (never mutate labels manually or force-delete leases).

The `skills/orchestune-worker/SKILL.md` skill provides a thin Pull-side wrapper for participating machines and pairs with running `orchestune-dispatch --apply --integrate-only -p <parent_issue_number>` (optionally with `--loop`) on the single control owner for integration and GC.

## 8. Local CI Evidence Storage and Task Completion (`orchestune complete`)

`orchestune complete` succeeds when it has posted the fixed Outcome Record, confirmed the corresponding Issue label (`status:done`, `status:blocked`, or `status:not-needed`), and durably saved the handoff and replay receipt in the shared ledger. Success does not mean the PR is merged, an independent not-needed review is approved, or the worktree is collected. `done` validates local CI, PR/head, child review evidence ([§4.5](#45-child-review-evidence-gate-and-layer-2-semantic-review-gate)) and token-limit evidence before publication; GC consumes that evidence. Legacy completion paths still perform their own token-limit checks.

Run `orchestune complete --apply --issue <N> --pr <PR> --result done` from the claimed worktree; `blocked` requires `--reason`, and `not-needed` can also reserve an unclaimed Issue without creating a worktree. The command prints a completion ID before remote effects. To resume interrupted publication, repeat the same arguments with `--completion-id <ID>` using the matching claim marker, or the explicit completion ID for an unclaimed Issue. A changed request or owner/generation cannot overwrite the frozen request. After handoff, replay returns the stored result even if a later policy queued the Issue or GC removed the active entry; it does not restore old labels.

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
  - Quint verification runs conditionally only when `specs/`, `orchestune/dag/`, `orchestune/dependencies/`, `orchestune/dispatch/`, `orchestune/ledger/`, `scripts/quint-check.*`, `package.json`, `package-lock.json`, `tests/test_quint*.py`, or `tests/*stateful*.py` change, or when selected tests include `test_quint*`.
- **Recommended 2-CPU VM profile (e.g. Antigravity VM)**:
  - `ORCHESTUNE_TEST_WORKERS=2`: Caps pytest-xdist workers to 2 to avoid oversubscription on 2-CPU hosts.
  - `ORCHESTUNE_SHARED_MYPY_CACHE=1`: Shares `<git-common-dir>/mypy_cache` across worktrees (enabled by default; set `ORCHESTUNE_SHARED_MYPY_CACHE=0` to opt out).
  - `ORCHESTUNE_LOCAL_CI_TIMING=1`: Emits per-phase `[local-ci-timing]` durations to stderr.
  - When `TMPDIR` is unset on Linux, `local-ci.sh` automatically probes executable `/dev/shm` for pytest temporary directories and cleans them up on exit.

## 9. Garbage Collecting Handoff-Ready Tasks (`orchestune gc`)

After `orchestune complete` records an Outcome and the related PR is merged, run the dedicated GC command from the primary checkout to release the reservation. It also supports interactive tasks that have no parent Issue.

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

An interactive claim whose Issue or PR is already `CLOSED`/`MERGED` (for example, when `orchestune complete` never ran after an override merge) is released by both the Dispatcher GC phase and `orchestune gc --apply`, so it no longer blocks later claims with `footprint_overlap`. A claim is released only when it is interactive, no completion journal, stage or reservation owns it, the live Forge state is closed, and the same checks as `orchestune recover` pass (repository identity, marker generation, launch phase, no live process). The release removes the active entry and records a `release` recovery receipt with reason `closed-target:<CLOSED|MERGED>`; the worktree, branch and claim marker are retained, so remove them yourself after checking for uncommitted work. Preview shows `would_release` with reason `closed_target`. An open target is left alone, and a Forge error is held.

All writers using the same resolved state path share its reentrant ledger lock across bounded remote operations and durable saves; physical removal also holds the per-worktree claim lock. Different state paths do not share that exclusion boundary. Running/current worktrees and ownership mismatches remain protected. If GC reports `current_worktree`, rerun from the primary checkout. Old `handed_off_to_gc` records are held for explicit evidence migration rather than automatically promoted; resume a recoverable publication through `complete` with its original completion ID and matching claim marker.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--apply` | disabled | Apply decisions and advance completion policies. |
| `--state <path>` | primary checkout's `run_state.json` | Select the ledger path. Relative paths are based on the primary checkout. |
| `--timeout <seconds>` | `0` | Lock wait time for the ledger and claim lock. Negative and non-finite values are argument errors. |

## Runtime Ledger Compaction and Artifact Pruning (`orchestune maintenance`)

Safely compacts growing `events.jsonl` and `run_state.json` ledgers and prunes old dispatch reports, `.orchestune/tmp/`, and completed `logs/` under the single-owner lock. Preview is the default (read-only); archives, updates, and deletions happen only when `--apply` is passed.

```bash
# Preview or apply ledger compaction
orchestune maintenance compact [--target all|events|run-state] [--keep-days 14] [--keep-lines 500] [--no-archive] [--json] [--apply]

# Preview or apply pruning of old reports, tmp directories, and logs
orchestune maintenance prune [--target all|reports|tmp|logs] [--keep-days 14] [--keep-latest 5] [--json] [--apply]
```

### `orchestune maintenance compact` Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--target` | `all` | Compaction target (`all` / `events` / `run-state`). |
| `--keep-days` | `14` | Retention window in days (integer `>= 0`). For `events`, kept lines are the union with `--keep-lines`; for `run-state`, sets the retention age for completed historical records. |
| `--keep-lines` | `500` | Trailing lines of `events.jsonl` always retained (integer `>= 0`). |
| `--no-archive` | disabled | Skip writing `.gz` archives under `.orchestune/archives/` when `--apply` is used. |
| `--json` | disabled | Emit machine-readable JSON output. |
| `--apply` | disabled | Apply compaction and archiving (preview only when omitted). |

- Compacting `events.jsonl` aggregates every compacted `promotion_events` `intent_id` (deduplicated and sorted) into a leading `compaction_checkpoint` line and verifies exact equality with `confirmed_promotion_intent_ids` before atomic replacement. Any malformed JSON or invalid `promotion_events` entry fails closed without modifying the original file.

### `orchestune maintenance prune` Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--target` | `all` | Pruning target (`all` / `reports` / `tmp` / `logs`). |
| `--keep-days` | `14` | Minimum age in days for deletion eligibility (integer `>= 0`). |
| `--keep-latest` | `5` | Latest report entries always kept per parent Issue (integer `>= 1`). |
| `--json` | disabled | Emit machine-readable JSON output. |
| `--apply` | disabled | Delete eligible artifacts (preview only when omitted). |

### Protected Resources (Never Deleted or Mutated)

- **Exclusive locking**: If `.dispatch-loop.lock` or `run_state.lock` is held, maintenance refuses to run and exits with code `2`.
- **`run_state.json` protections**: `active_worktrees`, `pending_lock_release_notices`, `last_reconciled_at`, incomplete `completion_journal` / `completion_reservations` (non-`handed_off` or with pending downstream policies), `InvalidLedgerRecord` entries, and future `usage_limit_cooldowns` are always preserved.
- **`prune` protections**: Files referenced by `active_worktrees` (`launch_log_path`, `worktree_path`, `claim_id`, `issue_number`), artifacts referenced by incomplete `completion_journal` / `completion_reservations`, active `.lock` / `.report.lock` files and their directories, the latest `--keep-latest` reports per parent Issue, symlinks, and any path escaping its managed root are always skipped.

### Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Success (preview completed, `--apply` succeeded, or no-op) |
| `1` | I/O error, or fail-closed abort due to corrupt data / self-verification mismatch |
| `2` | Invalid arguments or configuration (e.g., negative `--keep-days`, `--keep-latest < 1`), or lock contention (`.dispatch-loop.lock` / `run_state.lock` held) |

### `RunState` Responsibility Classification and Rebuildability Policy

All `run_state.json` fields fall into three categories, with **GitHub (Issue state, labels, PRs) and local state (worktrees, live PIDs) always treated as the authoritative Source of Truth**:

| Category | Fields | Policy |
| :--- | :--- | :--- |
| Volatile active leases | `active_worktrees`, `usage_limit_cooldowns` | Active leases and future cooldowns are always protected; expired cooldowns are compacted. Keeps a clean boundary for future Git-ref remote leases (#1952). |
| Runtime caches | `launch_history`, `completed_worktrees`, `task_reclaim_counts`, `task_reclaim_lookup_cursor`, `last_reconciled_at` | Entries past the retention window or for closed Issues are archived and pruned; `task_reclaim_lookup_cursor` is clamped to the remaining length. |
| Crash-recovery and audit history | `pending_lock_release_notices`, `completion_journal`, `completion_reservations`, `completion_replay_receipts`, `recovery_receipts` | Incomplete records, `InvalidLedgerRecord`, and active references are always preserved. Completed (`handed_off`) historical entries past retention or for closed Issues are archived and compacted so stale reservations cannot permanently block follow-up work or GC (#1972). |

## Local claim recovery (`orchestune recover`)

Local claim resume, footprint amendment and completion no longer read or write
owner token files. They verify the caller's claim generation, Git common directory,
registered worktree and checked-out branch. Existing token files can remain;
`owner_token_digest` in old state/journals remains readable as compatibility metadata,
and no bulk state migration is needed. Routine API authentication is unchanged.

A marker identifies a worktree generation, not an OS process. Stop old agents
before reusing that worktree: a process that reads a replaced marker cannot be
distinguished from the new agent. Service callers should keep the expected claim
ID captured at launch; that old ID remains rejected after reassignment.

Run diagnosis from the primary checkout. Preview is read-only:

```bash
orchestune recover --issue <N>
orchestune recover --issue <N> --claim-id <ID> --reason "worker stopped" --apply
# Repair a missing marker before resuming a pending completion:
orchestune recover --issue <N> --claim-id <ID> --reason "marker lost" --restore-marker --apply
```

Use the claim ID from diagnosis. Apply repeats checks under the shared state lock
and worktree lock. Live workers, uncertain/external launches, changed generations,
foreign repositories and unfinished completion publication are held. Reconcile
uncertain launches with Dispatcher; restore the marker and resume publication with
its completion ID. Both interactive and dispatch claims are supported once stopped.
`--state <path>` selects the same ledger used by Dispatcher.

Release removes only that active reservation and saves a durable recovery receipt
with its generation and reason. It retains dirty work, commits, worktree, branch,
other claims, counters, intents and completion evidence. It leaves GitHub state
unchanged; use the existing engine/Outcome lifecycle for requeue, completion or
closure. Dispatcher does not resurrect the explicitly released generation.
Repeated release is idempotent. Do not delete the entire `run_state.json`.
A repeated release with the same claim ID returns `already_released` with diagnostics
from the saved receipt: `release_operation`, `release_reason`, `released_at`, `worktree`,
`worktree_action` and the current `worktree_status` (`clean`, `dirty`, `unknown` or `absent`).
Use them to tell whether the worktree still exists and who released it. Every worktree
removal by Orchestune GC also appends one line to `worktrees/worktree-removals.jsonl` before
deleting it (`removed_at`, `worktree_path`, `branch`, `claim_id`, `reason`, `pid`, `argv0`,
and `ignored_entries`, the count of items under `.orchestune/tmp/`, which are git-ignored
session files that the removal also deletes). Logging is best-effort: a failed write only
prints a warning and the removal proceeds, and the log keeps only its newest half once it
exceeds 1 MiB. A missing worktree with no matching line is therefore inconclusive; it does
not prove the removal happened outside Orchestune GC.

### Operator-confirmed external stop

First stop the execution on the provider side, verify its execution ID, terminal
state and artifacts, and keep it stopped. From the primary checkout, preview:

```bash
orchestune recover --issue <N> --claim-id <CLAIM> --external-id <EXECUTION> \
  --launch-attempt-id <ATTEMPT> --confirm-external-stopped \
  --reason "execution URL and verified stop result"
# Add --apply to the same arguments after inspecting the preview.
```

Claim/external IDs and a nonblank reason are required even for preview. Supply
the exact attempt ID when the active ledger has one; omit the option when it
does not. This command sends no stop/cancel request, kills no PID, and cannot be
combined with `--restore-marker`. It retains worktree, branch, marker and GitHub
state. `--state` follows the usual shared-workspace path rules.

Inspect `runtime_state`, `stop_evidence_source` and
`provider_observation_reason`: fresh `running` always refuses recovery, `stopped`
uses provider evidence, and `unknown` uses the operator's confirmation. Missing
authentication, unsupported lookup or unproven provider identity is unknown;
invalid configuration refuses with `provider_config_invalid`. Apply independently
rechecks identity, PID, marker, completion and runtime under locks.

With no current completion, apply atomically records confirmation and release,
removes only the active entry, and returns `external_stop_confirmed_released`.
Pending completion, handed-off completion or a current-generation journal keeps
the entry with `external_stop_confirmed_active_retained`; resume the existing
completion (journal-only reports `completion_resume_required`) or let GC collect
a verified handoff. `completion_state_invalid` requires the usual publication
investigation; do not replace that with ledger edits, label changes or force release.
After release, use the normal requeue or completion/PR integration workflow.

Preview actions are `would_external_stop_confirm_release` and
`would_external_stop_confirm_active_retained`. Replays keep the first reason,
timestamp and snapshot, returning `already_external_stop_confirmed_released`,
`already_external_stop_confirmed_active_retained`, or
`already_external_stop_confirmed_active_absent` if another lifecycle removed the
entry. The last result does not assert that recover released it. A new execution
generation or ambiguous/corrupt evidence refuses. Success exits 0, refusal 43;
invalid external argument combinations are argument errors.

GC can use the saved operator confirmation only for unknown runtime and the same
repository and fixed execution identity. Completion progress does not invalidate
it; ownership, claim time, branch, attempt or start-time changes do. It has no TTL
and never overrides a fresh running observation. Normal Outcome, merge, ownership,
completion and WIP preservation requirements still apply.

A merged PR can be completed from its claim worktree with the usual `complete`
command when Issue, claim creation time, head, expected base, repository, merge
reachability and reopening history match. CI and publication requirements still
apply, including merges into a parent branch. Missing proof holds completion.

### Operator recovery to human review (`--release-to-review`) (#1643)

When an abandoned interactive claim blocks dispatch due to footprint overlap (`ClaimConflictReason.FOOTPRINT_OVERLAP`), the Dispatcher GC phase diagnoses unattended interactive claims (`InteractiveClaimInspectionRequired`) without mutating state. An operator can explicitly inspect and release the claim to human review:

```bash
# Preview
orchestune recover --issue <N> --claim-id <ID> --release-to-review --reason "abandoned interactive claim inspection"
# Apply
orchestune recover --issue <N> --claim-id <ID> --release-to-review --reason "abandoned interactive claim inspection" --apply
```

This verifies that the target Issue is `OPEN`, checks that `claim_id` matches the Issue footprint if present, refuses completed (`status:done`), cancelled (`status:not-needed`), or already-escalated issues, transitions the status label to `status:blocked-human-review`, cleans up the active worktree entry, and records a durable recovery receipt with reason `operator:release-to-review`. If the claim was already released previously, `--release-to-review --apply` updates the status label on GitHub and reconciles the receipt without error.

### Releasing an orphaned `status:in-progress` issue (`--release-abandoned-in-progress`) (#2025)

When an issue is left with `status:in-progress` on GitHub even though no local claim, local worktree, remote task branch, or open PR exists, an operator can release it safely with fail-closed verification:

```bash
# Preview (default target status: queued)
orchestune recover --issue <N> --release-abandoned-in-progress --reason "orphaned in-progress issue after crashed worker"

# Apply (transition back to status:queued)
orchestune recover --issue <N> --release-abandoned-in-progress --reason "orphaned in-progress issue after crashed worker" --apply

# Transition to human review instead (supports --json)
orchestune recover --issue <N> --release-abandoned-in-progress --target-status blocked-human-review --reason "requires manual check" --json --apply
```

Before mutating anything, this command verifies all preconditions and stops with `held` if any check fails:
- The target issue is `OPEN` and currently holds `status:in-progress`.
- Local `run_state.json` has no active claim, pending completion reservation, or unhanded-off completion journal entry for the issue (if an active claim exists, it directs you to `--release-to-review`).
- No local Git worktree exists for a task branch matching the issue.
- No open PR matches the issue or its task branch (if an open PR exists, it directs you to `orchestune claim <N> --adopt-pr <PR> --apply`).
- No remote task branch for the issue exists on `origin`.

When all preconditions pass with `--apply`, it transitions `status:in-progress` to `--target-status` (`queued` by default, or `blocked-human-review`) and posts an audit comment (`<!-- orchestune:abandoned-in-progress-recovery -->`) recording the verified preconditions.


## Launch control defaults and migration (#1154)

`max-concurrent` (default `2`, counted from `active_worktrees` including interactive
claims) is now the primary launch control. `max-launches-per-window` is unset by
default, so launches are no longer throttled to one per hour. Launch history is still
recorded while unset, so setting `0` or a positive value later takes effect immediately
against recent launches. Setting it back after the history was trimmed by a shorter
window does not restore dropped records.

To keep the former behavior ("1 launch per hour", token aggregation over 1 hour, no
timeout), set all three explicitly:

```toml
max-launches-per-window = 1
window-seconds = 3600
task-timeout-seconds = 0
```

Setting `max-launches-per-window` while omitting `window-seconds` now means "per 2 hours".
`window-seconds` also drives `max-tokens-per-window` aggregation, aging normalization and
launch-history retention. A limit of `0` only stops new launches; GC, timeouts and label
synchronization keep running. To stop everything, stop the dispatcher itself.

### External executions are held until stopped

The GC releases a slot for an external (cloud) execution when the provider reports
a non-resumable terminal state, or unknown runtime has a valid operator confirmation
for the exact execution generation. PR/Outcome state (merged/closed PR,
handoff-ready) says whether the *work* is complete, not whether the cloud run can still
execute code. When the runtime state is running, unknown, unsupported, or the lookup
fails, the GC keeps `active_worktrees` and the execution handle, sends the Issue to
`status:blocked-human-review`, and never auto-requeues it. This applies to timeouts,
stale-ledger cleanup after `status:in-progress` is removed, and completion collection.
When the work is already complete (merged PR or Outcome) but the run is not confirmed
stopped, the GC keeps the completion result labels and instead posts one Issue comment
explaining the held slot (it is posted again only when the reason changes).
Currently only Codex Cloud can report a stopped state (`ready`, `applied` and `error`
from `codex cloud list` are stopped; `pending` is running); other external targets (for
example Cloud Routine) remain held without operator confirmation, including after
they finish. Check the cloud-side run and artifacts, stop it there if needed, and
use the operator-confirmed external recovery procedure above.

## Dispatch status (`orchestune status`)

`orchestune status` adds the same guidance block to each active worktree already shown. It covers only worktrees in the current snapshot. A `blocked` label alone is not proof of a dependency wait. A failed label fetch or an expired cache is shown as evidence state, and the text does not assert auto-resume, a confirmed stop, or completion. Dispatcher liveness is not observed, so queued and similar states stay conditional.

When `--watch` cannot fit the details, the frame keeps each target, whether attention is needed, and `orchestune status` as the way to read the rest. TTY and plain output carry the same meaning. Status does not gain a JSON mode.

### Parent dashboard

`orchestune status -p <N>` or `orchestune status --parent-issue <N>` without `--dispatch-report` auto-detects that parent's latest `result.json` and shows child progress, active sessions, integration state, and next actions. `--report-dir` is optional. When it is omitted, the command uses the configured report directory, or `.orchestune/reports/dispatch` when the configuration has none. `--watch` (or `-w`) is allowed; child issue and integration-attempt data fetched from the GitHub API use a 30-second TTL cache, showing `stale` when a fetch fails with an expired cache or `unavailable` when no cache exists.

```text
orchestune status -p 100
orchestune status -p 100 --watch
```

When `--watch` cannot fit the details, the frame keeps the parent summary, what needs attention, `orchestune status -p <N>`, and the refresh footer. The command is read-only. Status has no JSON output (`--json`).

### Last observation of a parent integration

`orchestune status --parent-issue <N> --dispatch-report <result.json>` reads one result file that dispatch saved and shows why that parent's integration stopped and what to do next. The result file is the absolute path printed as `report saved:` on dispatch stdout. When `--report-path` is omitted, the default is `.orchestune/reports/dispatch/parent-<N>/<run-id>/result.json`.

```text
orchestune status --parent-issue 100 --dispatch-report .orchestune/reports/dispatch/parent-100/<run-id>/result.json
```

`--dispatch-report` requires `--parent-issue` and cannot be combined with `--watch`. `--parent-issue` alone, or with `--watch`, shows the parent dashboard. `orchestune status` and `orchestune status --watch` without a parent flag still show active worktrees.

The text is the last observation. Elapsed time alone does not mean a retry already ran or the block is cleared. The file is enough when no worktree is active. A child Issue number, target SHA, integration PR, or next retry time that is absent from the record is left off the screen. Preview, another parent, another repository, an old file, an unknown version, a corrupt file, an integration that did not run, and a reason outside this view all say the current state is unknown and point at that parent's apply result. The read does not update Issues, recover state, start workers, or save state.

## Blocked-human-review marker census (`orchestune blocked`)

`orchestune blocked` counts known markers on comments of open issues labeled `status:blocked-human-review`. It is read-only. It does not change issues, labels, or comments, and it does not follow related pull requests or parent issues. The counts are not a judgment of why work stopped.

```bash
orchestune blocked
orchestune blocked --detail
orchestune blocked -d -p 100
orchestune blocked --json
```

Default non-TTY output and `--json` remain fully backward-compatible. Default human output is limited to issue numbers, category names, and counts, without exposing comment bodies. `--detail` (`-d`) prints a Rich TTY triage table (or plain-text table when not a TTY) with titles and next commands. `-p` (`--parent-issue`) limits the census to children of that parent issue. An issue with no comments is shown as having no comments and is not added to the counts. When no issue matches, the text says so. `--json` prints only category names and counts, with every category set to 0 when nothing matches. A failed list or comment read, a comment body of the wrong type, or a list that reaches 1,000 issues exits 1 and prints no partial counts.

---

## 10. Local autonomous trial (`orchestune trial`)

The `trial` subcommands provide a self-contained local experience for running an autonomous coding cycle on a single task without GitHub configuration or remote repositories.

Text from `status`, `result`, `start`, and `resume` uses the same guidance block as `workflow next`. An action without the current approval digest, worktree digest, or attempt id is not shown as a command. An unconfirmed stop says to check the process and artifacts first and does not offer `--confirm-stopped` as an executable command. `--json` does not include the block.

### CLI Grammar

```text
orchestune trial start [--request TEXT | --request-file FILE] [--repo PATH] [--agent claude|codex] [--ci-command TEXT]
orchestune trial status [ID] [--repo PATH] [--json]
orchestune trial resume [ID] [--repo PATH] [--approve-plan DIGEST] [--confirm-stopped ATTEMPT_ID] [--confirm-worktree DIGEST] [--request-file FILE] [--ci-command TEXT]
orchestune trial result [ID] [--repo PATH] [--json]
orchestune trial result [ID] --decision keep|adopted [--repo PATH] [--json]
```

- `--repo`: Target repository root path (defaults to current working directory `cwd`).
- `--request`: Request text given inline. Cannot be combined with `--request-file`. Blank, non-UTF-8, or over 1 MiB of UTF-8 text is rejected before any agent is launched.
- `--request-file`: Path to task description text file. Must be strict UTF-8, non-empty, and up to 1 MiB. Cannot be combined with `--request`. Note: Keep the request file outside the repository worktree (e.g. `../trial-request.txt`) so that the working directory remains clean for `trial start`.
- When both `--request` and `--request-file` are omitted: an interactive TTY prompts for the request as one line (`依頼を入力してください (1行): `); a non-interactive run fails with exit code 2 without reading standard input. EOF at the prompt exits 2; `Ctrl+C` exits 130.
- `ID`: 32-character hexadecimal string representing the unique trial ID (or attempt ID for `--confirm-stopped`). When omitted, `status`, `resume`, and `result` use the active trial for `--repo` (the store's `active_trial_id()` is read exactly once). No active trial reports `not_found`; a corrupt pointer or unsupported schema reports the store error. Recording a decision clears the active pointer, so a closed trial must be re-displayed with its explicit id.
- `DIGEST`: 64-character hexadecimal SHA-256 string for plan digest or worktree digest.
- `--ci-command`: CI verification command parsed without shell syntax evaluation. When specifying paths on Windows, use forward slashes and quotes (e.g. `"./scripts/local-ci.ps1"`).
- `--confirm-stopped`: Confirm a stopped background attempt ID; cannot be combined with other modification flags.
- `--approve-plan`: Cannot be combined with `--request-file` or `--ci-command`. May be combined with `--confirm-worktree` when digests match.

### Exit Code Table

| Operation / Outcome | Exit Code |
| :--- | :--- |
| `start` / `resume` reaching `ready`, or `planned` with `approval_required` | `0` |
| `start` / `resume` with `ci_missing`, discipline incompatible/unverified, `needs_attention`, budget exhausted, execution failure | `1` |
| Interrupted execution saved as `reason=interrupted`, or `Ctrl+C` while awaiting interactive prompt | `130` |
| Argument/input error, unknown ID, corrupt schema, precondition/lock failure, agent selection failure (`TrialError`) | `2` |
| `status` / `result` normal inspection display (even if trial is in `needs_attention`) | `0` |
| `status` / `result` unknown ID, corrupt state, or argument error | `2` |
| `result --decision` successful recording | `0` |
| `result --decision` rejected due to unconfirmed execution or head not included in base | `2` |

### Interactive vs Non-Interactive Flow
- **Interactive TTY** (`stdin.isatty() and stdout.isatty()`):
  If neither `--request` nor `--request-file` is given, the request is read as one line from the prompt `依頼を入力してください (1行): `. EOF at the prompt exits 2; `Ctrl+C` exits 130.
  When a plan is generated with `phase=planned` and `reason=approval_required`, the user is prompted:
  `この計画で開始しますか? (yes/no) [no]: `
  Entering `yes` immediately resumes execution with the plan digest. Entering `no` or sending EOF preserves the planned state and exits with code 0.
- **Non-Interactive**:
  Omitting both `--request` and `--request-file` fails with exit code 2 and does not read standard input.
  Outputs the plan and guidance, saves the planned state, and exits with code 0 with the exact command to resume:
  `orchestune trial resume <ID> --repo <PATH> --approve-plan <DIGEST>`

### Resuming After Interruption or Dirty Worktree
Acknowledgment and execution resumption are separated into two distinct steps to ensure safe state transitions without unintended side-effects:

1. **Acknowledge Stop / Dirty Worktree**:
   - **Stopped process**: If a previous run stopped unexpectedly or the controller terminated, first acknowledge the stop receipt:
     ```bash
     orchestune trial resume <TRIAL_ID> --confirm-stopped <ATTEMPT_ID> [--repo <PATH>]
     ```
     This records the stop confirmation, clears the pending attempt, and leaves the trial safely in `needs_attention` without executing any agent or CI processes.
   - **Dirty worktree**: If uncommitted changes exist in the worktree, acknowledge and approve the working state:
     ```bash
     orchestune trial resume <TRIAL_ID> --confirm-worktree <WORKTREE_DIGEST> [--repo <PATH>]
     ```
     This persists `approved_worktree_digest` and `approved_index_digest` without launching any processes.

2. **Resume Execution in a Separate Call**:
   After confirmation, invoke normal `resume` (or `resume --approve-plan <DIGEST>` if awaiting approval) to resume execution from the safe checkpoint:
   ```bash
   orchestune trial resume <TRIAL_ID> [--repo <PATH>]
   ```
   The trial safely advances through implementation, CI, and review to reach `ready`.

### Budget Constraints
A trial is bounded by finite budgets:
- Maximum 3 implementation/fix cycles.
- Maximum 3 review rounds.
Exhausting the budget transitions the phase to `needs_attention` with `reason=budget_exhausted`.

### Manual Adoption Flow
When a trial reaches `ready` and `ready_is_current` is true, the user can manually adopt the changes into their base branch:
```bash
# 1. Verify working tree is clean and on the base branch
git -C "<source_root>" status

# 2. Fast-forward merge the trial branch
git -C "<source_root>" merge --ff-only "<trial_branch>"

# 3. Record adoption decision in trial state
orchestune trial result <TRIAL_ID> --decision adopted --repo "<source_root>"

# Alternatively, to keep artifacts without adopting:
orchestune trial result <TRIAL_ID> --decision keep --repo "<source_root>"
```

## Launch context (`orchestune context`)

`orchestune context` rebuilds the local index and exports it as JSON. It has no `--apply`, `--no-apply`, or `--dry-run` flag, so it stays out of the preview and apply table at the top. An interactive session does not receive it automatically. The `context.json` file that dispatch writes in the worktree is a separate path.

### Rebuild and export

```bash
orchestune context rebuild --repository OWNER/REPO --issue 7
orchestune context export
orchestune context export --issue 7
```

`--db` defaults to `.orchestune/context-index.sqlite3` for both subcommands. `rebuild` requires `--repository` and one of `--parent-issue`, `--issue` (repeatable), or `--since`. A missing selector exits 2. A fetch or write failure exits 1. When the fetch fails, the command does not replace the index, so the existing file remains. Omit `--indexed-at` to use the current UTC time. `--max-pages` must be at least 1.

`export` prints the published index as JSON on stdout. When `--issue <N>` (and optional `--parent-issue`, `--tier2-limit`, `--max-bytes`, `--repository`) is given, it writes the bounded Tier 1–3 launch context for that issue using the same composition and budget rules. A missing or unreadable index exits 0 with `status` `unavailable` and an empty `artifacts` list. A corrupt file is moved to `<db>.corrupt.<nanoseconds>`.

### Tier 1 to Tier 3

The budget is UTF-8 bytes. It does not promise a tokenizer token cap.

| Tier | Contents | When it does not fit |
| :--- | :--- | :--- |
| Tier 1 | Child purpose, acceptance, footprint, and symbols; parent purpose and acceptance; confirmed outcomes of direct dependencies | Search rank does not drop it. Read it from the source of truth, not through the index |
| Tier 2 | BM25 hits from the local index, excluding the target issue, kept from the top while they fit the budget | Drop from the tail. Zero hits are allowed |
| Tier 3 | Source URLs from the kept Tier 2 hits | Bodies and diffs are not injected |

```text
context_status: ready | over_budget | unavailable
tier2_status: ready | reduced | unavailable | empty
reduction_reason: tier1_exceeds_budget | tier2_tail_dropped | null
Tier 2 missing: tier2_status=unavailable, hits=0, Tier 1 kept
defaults: tier2_limit=3 local_bytes=32768 cloud_bytes=8192
tier2: exclude target issue; min_score=1.0; min_score_ratio=0.5
acceptance: standard heading, then fallback heading, then checklist outside fences and Footprint
```

Acceptance uses a standard heading such as `受け入れ条件` first. When that is empty, it uses a fallback heading such as `期待される挙動` or `設計案・実装アプローチ`. When neither exists, it uses Markdown checklist lines outside code fences and `Footprint`. When none of those exist, acceptance stays empty and purpose is not copied.

Tier 2 drops the target issue before search. Remaining hits below an absolute score of 1.0, and below 50% of the top score, are removed. Zero remaining hits use `tier2_status` `empty`, which is separate from a missing index.

### Degradation

- `over_budget`: Tier 1 alone exceeds the budget. `reduction_reason` is `tier1_exceeds_budget`. Tier 1 stays whole and Tier 2 is empty.
- `unavailable`: Tier 1 could not be read. Tier 1 is empty and dispatch keeps the existing launch text. Do not count that launch as a successful required-input fetch.
- A missing, corrupt, or failed Tier 2 index degrades to 0 hits, as in `Tier 2 missing` above. `context_status` stays `ready` when Tier 1 fits. A readable index with no hits uses `tier2_status` `empty`, which is separate from a missing index.
- Tail trimming that stays inside the budget uses `tier2_status` `reduced`, `reduction_reason` `tier2_tail_dropped`, and `context_status` `ready`.

In an interactive session, read the JSON from `orchestune context export --issue <issue_number>` before implementation. Do not use it as a substitute for the `context.json` dispatch writes. Keep using `orchestune claim`, completed dependencies, and the stale-read gate.

## Interactive Configuration (`orchestune config`)

Create or edit a repository's `orchestune.toml` interactively without hand-editing TOML keys:

```bash
# Create a new orchestune.toml interactively
orchestune config init

# Edit an existing orchestune.toml interactively
orchestune config edit
```

Both `init` and `edit` accept:

- `--project-dir <path>`: target repository directory (defaults to the nearest Git root, or the current directory when omitted).
- `--tui` / `--no-tui`: launch the Textual TUI (requires `orchestune[tui]`) or force the line-by-line interactive prompt.
- `--lang {ja,en}`: select the UI language in TUI mode.

## Scratch Session Directories (`orchestune scratch`)

Create a unique, gitignored session directory under `.orchestune/tmp/<artifact>-<issue_or_task>-<UTC timestamp>-<random>/` for transient plans, PR bodies, review replies, and verification artifacts:

```bash
orchestune scratch create planning my-task
orchestune scratch create task 123 --project-dir /path/to/worktree
```

- `artifact`: artifact category such as `planning`, `task`, or `pr`.
- `issue_or_task`: issue number or short task slug.
- `--project-dir <path>`: target project or worktree directory (defaults to the Git root of `cwd`).
