---
name: "orchestune-worker"
description: "Pull-side worker skill for participating machines/clones to claim eligible tasks via `orchestune agent claim --next`, delegate implementation to repo skills, and report completion."
version: "1.0.0"
category: "Development"
input_schema:
  type: "object"
  properties:
    parent_issue_number:
      type: "integer"
      description: "Optional parent EPIC issue number to pull eligible child tasks from. When omitted, auto-discover across open EPIC issues via `--any-parent`."
    parent_labels:
      type: "array"
      items:
        type: "string"
      description: "Optional EPIC labels to filter on when `parent_issue_number` is omitted (passed as repeatable `--parent-label`)."
    ttl_seconds:
      type: "integer"
      description: "Optional remote lease TTL in seconds (recommended: `3600` for ephemeral/scheduled Web AI sessions; CLI default: `14400`)."
    max_tasks:
      type: "integer"
      description: "Optional maximum number of tasks to execute sequentially (default: 1)."
output_schema:
  type: "object"
  properties:
    status:
      type: "string"
      description: "Final worker status (completed, no_eligible_task, conflict, or error)."
    issue_number:
      type: "integer"
      description: "Claimed child issue number, if any."
---

# Orchestune Worker Skill (Pull Mode)

This skill is the **Pull-side execution counterpart** to `orchestune-dispatch` (the Push-side control plane).
Use it from any participating machine, separate clone, or interactive coding session (IDE, Antigravity, cloud chat, or local CLI) to safely pull eligible tasks via `orchestune agent claim --next`, implement them in an isolated worktree, and hand them back to the Integrator.

> [!NOTE]
> **User-Facing Response Language**:
> While this skill instruction is written in English, all user-facing explanations, status summaries, questions, and responses must use the user's preferred language (e.g., Japanese if the user interacts in Japanese).

## Scope & Delegation

This skill is a **thin Pull wrapper**. It does **not** redefine coding, TDD, CI, PR, or review rules.
It also serves as the entry point when a direct implementation request (such as `impl #<parent>`) targets a parent EPIC issue and automatically falls back to Pull mode.
Once a task worktree is claimed, delegate all development steps to the target repository's `AGENTS.md` and development workflow skill (such as `local-ci-developer` or `workflow-template`).

## Guardrails

- **Never mutate GitHub labels directly** (never run `gh issue edit --add-label` or `--remove-label`).
- **Never force-delete or overwrite remote leases** (`refs/orchestune/leases/*`).
- **Never run `orchestune-dispatch` concurrently from a Pull worker**; a single control/integration owner manages `dispatch`, `gc`, and `integrator`.
- **Keep all implementation, CI, PR, and `complete` commands inside the claimed `worktree_path`.**

## Workflow

### Step 1: Verify Prerequisites & Bootstrap Checkout

Before claiming any task, prepare the repository and verify prerequisites:

1. **Repository bootstrap (ephemeral VM / uncloned workspace)**:
   - If the repository is not cloned yet, use a blobless partial clone to minimize startup cost:
     ```bash
     git clone --filter=blob:none <repo_url>
     cd <repo_dir>
     ```
   - If using an existing checkout, verify `git status --short` (stop if uncommitted changes would interfere with worktree setup) and refresh remote refs with `git fetch --prune`.
2. **Authentication check (Fail-Closed)**:
   - Run `gh auth status` to verify GitHub CLI authentication (e.g., via `GITHUB_TOKEN` or a Fine-grained PAT).
   - **Minimum Fine-grained PAT repository permissions**: `Contents` (Read and write), `Issues` (Read and write), `Pull requests` (Read and write), `Actions` (Read-only), and `Checks` (Read-only).
   - If unauthenticated or token permissions are insufficient, **stop safely without mutating state, creating worktrees, or retrying**.
3. **CLI availability**:
   - Run `orchestune --version` to verify the `orchestune` CLI is installed and available.
4. **Target scope selection**:
   - If `parent_issue_number` is provided (or inferred from a `parent/issue-<N>` branch), target that specific EPIC with `-p <parent_issue_number>`.
   - If `parent_issue_number` is omitted, use `--any-parent` to auto-patrol all open, unblocked, unheld EPIC issues (optionally narrowed by repeatable `--parent-label <label>` from `parent_labels`).

### Step 2: Lightweight Pre-Check & Claim the Next Eligible Task

#### 2.1 Dry-Run Pre-Check (Quota-Saving)

Always run a read-only dry-run pre-check before mutating state or creating a worktree:

```bash
# Auto-patrol across all open EPIC issues (when parent_issue_number is omitted)
orchestune agent claim --next --any-parent --json

# Auto-patrol narrowed by EPIC label(s)
orchestune agent claim --next --any-parent --parent-label <label> --json

# Or target a single EPIC explicitly
orchestune agent claim --next -p <parent_issue_number> --json
```

- If the dry-run exits with **`23` (`NO_ELIGIBLE_TASK`)**, **exit immediately** without creating a worktree, running `uv sync`, or doing further file/LLM exploration. Read `skips` from the JSON output and report a normal `no_eligible_task` summary.

#### 2.2 Acquire Claim & Remote Lease

When the dry-run finds an eligible candidate (Exit `0`), acquire the task and its remote CAS lease using the **same scope filters** (`--parent-label` flags if `parent_labels` is configured, because preview filters are not retained across invocations).
For ephemeral or scheduled Web AI sessions, pass a short lease TTL (`--ttl 3600`, or `ttl_seconds` if configured; CLI default is `14400`) so that if the VM times out or disappears, the control plane (`orchestune-dispatch --apply --integrate-only`) can safely recover the expired lease:

```bash
# Auto-patrol with short TTL for ephemeral/scheduled sessions
orchestune agent claim --next --any-parent --apply --ttl 3600 --json

# Auto-patrol with EPIC label filter(s) preserved from Step 2.1
orchestune agent claim --next --any-parent --parent-label <label> --apply --ttl 3600 --json

# Or target a single EPIC explicitly
orchestune agent claim --next -p <parent_issue_number> --apply --json
```

Branch strictly on the exit code and JSON payload:

- **Exit `0` (Claimed)**:
  - Parse `issue_number`, `parent_issue_number`, `claim_id`, `branch`, `worktree_path`, and `base_ref` from the JSON output.
  - Also inspect `existing_pr_number`, `existing_pr_branch`, `existing_pr_head_sha`, and `existing_pr_rollback_reason` (for rolled-back `status:queued` tasks). When `existing_pr_number` is non-null, `claim --next` has already checked out and synced `existing_pr_branch` into `worktree_path` (avoiding non-fast-forward or divergent-history branches).
  - Change working directory into `worktree_path` (`cd <worktree_path>`).
- **Exit `23` (`NO_ELIGIBLE_TASK`)**:
  - Read `skips` from the JSON output, summarize why no task is currently eligible (e.g., dependencies, distributed footprint conflicts, active remote leases), and exit normally. Do not treat Exit `23` as an error.
- **Exit `24` (`REMOTE_LEASE_CONFLICT`) or any other non-zero exit**:
  - Report the conflict or diagnostic error clearly to the user and stop safely without retrying destructively or modifying labels manually.

### Step 3: Implement, Verify, PR, and Review

Inside `worktree_path`:

1. Read and follow the target repository's `AGENTS.md` and development workflow skill (`local-ci-developer`, `workflow-template`, etc.).
   Because `claim --next` has already secured the issue, `worktree_path`, and remote lease, when delegating to `local-ci-developer`,
   skip **Step 2** (issue creation) and **Step 2.5** (re-running `orchestune agent claim <N>`), and execute **Step 1** (plan creation and reviewer resolution)
   and **Step 2.6** (impact scope determination) onward.
2. Complete TDD/implementation, local or remote CI verification, PR creation/update targeting `base_ref` (`parent/issue-<N>`), and the required PR review loop.
   - **Rolled-back task with an existing open PR (`existing_pr_number` is set)**:
     Do **not** open a duplicate PR; review `existing_pr_rollback_reason` (and Issue/PR comments),
     push fix commits directly to the adopted `existing_pr_branch` / `branch`, and complete the review loop
     on that existing PR. (For orphaned PRs marked `status:blocked-human-review`,
     use explicit `orchestune agent claim <N> --adopt-pr <PR> --apply` instead.)
3. If you need to touch files outside the declared Footprint during implementation, expand the held reservation and remote lease safely before committing:

```bash
orchestune agent claim <issue_number> --apply --amend-footprint --add-path <path>
```

### Step 4: Report Completion and Release Lease

From inside `worktree_path`, finalize the task via `orchestune agent complete --apply` (see `local-ci-developer` [Completion commands](../local-ci-developer/SKILL.md#completion-commands) for the canonical option contract such as `--pr`, `--reviewer`, `--review-reply`, and `--read-evidence`):

```bash
orchestune agent complete --apply --issue <issue_number> --pr <pr_number> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md
```

This posts the canonical Outcome Record to the Issue, updates labels through Orchestune's state machine, and releases the remote lease (`refs/orchestune/leases/issue-<N>`) so the control plane (`orchestune-dispatch --integrate-only`) can integrate the PR.

### Step 5: Optional Continuous Loop

- By default, stop after completing **one** task (or hitting Exit `23`).
- Only if the user explicitly asks to process multiple tasks or run "until empty", return to Step 2 from the primary checkout until either the requested task count is reached or `orchestune agent claim --next` returns Exit `23`.
