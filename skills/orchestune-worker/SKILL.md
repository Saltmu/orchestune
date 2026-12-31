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

Thin **Pull-side wrapper** counterpart to `orchestune-dispatch`. Pulls an
eligible child task via `orchestune agent claim --next`, delegates development
inside the claimed worktree to the repo's `AGENTS.md` and workflow skill
(`local-ci-developer` or `workflow-template`), and reports completion. Also acts
as the fallback when `impl #<parent>` targets a parent EPIC issue.

> [!NOTE]
> **User-Facing Response Language**: Instructions are in English; write all
> user-facing summaries, questions, and replies in the user's preferred language.

## Guardrails

- Never mutate GitHub labels directly (`gh issue edit --add-label`/`--remove-label`).
- Never force-delete or overwrite remote leases (`refs/orchestune/leases/*`).
- Never run `orchestune-dispatch` from a Pull worker (the single control plane
  owns `dispatch`, `gc`, and `integrator`).
- Never bypass shared multi-EPIC control state (`max-active-epics >= 2`,
  reservation protocol generation, effective config generation, or
  `stale-read-gate = "required"`) with local serial settings (`1`/unset). On
  protocol/generation mismatch or `migrating`/`unknown` shared state, stop
  without claiming or mutating state and report the required migration steps.
- Run all implementation, CI, PR, and `complete` commands inside `worktree_path`.

## Workflow

### Step 1: Bootstrap & Preflight

1. **Checkout**: if uncloned, run `git clone --filter=blob:none <repo_url> && cd <repo_dir>`.
   Otherwise verify a clean `git status --short` and run `git fetch --prune`.
2. **Auth (Fail-Closed)**: run `gh auth status`. Required Fine-grained PAT
   repository permissions: `Contents` (R/W), `Issues` (R/W), `Pull requests`
   (R/W), `Actions` (Read-only), `Checks` (Read-only). Stop safely on auth failure.
3. **CLI**: verify `orchestune --version`.
4. **Scope**: use `-p <parent_issue_number>` if provided (or inferred from
   `parent/issue-<N>`); otherwise use `--any-parent` (optionally with repeatable
   `--parent-label <label>` from `parent_labels`).

### Step 2: Dry-Run Pre-Check & Claim

#### 2.1 Dry-Run Pre-Check (Quota-Saving)

Run a read-only preview first:

```bash
orchestune agent claim --next --any-parent [--parent-label <label>] --json
# Or target one EPIC:
# orchestune agent claim --next -p <parent_issue_number> --json
```

On **Exit `23` (`NO_ELIGIBLE_TASK`)**, exit immediately without creating a
worktree or running `uv sync`; summarize `skips` as `no_eligible_task`.

#### 2.2 Acquire Claim & Remote Lease

On Exit `0`, apply with the **same scope filters** (use `--ttl 3600` or
`ttl_seconds` for ephemeral/scheduled sessions; CLI default is `14400`):

```bash
orchestune agent claim --next --any-parent --apply --ttl 3600 --json
orchestune agent claim --next --any-parent --parent-label <label> --apply --ttl 3600 --json
# Or target one EPIC:
# orchestune agent claim --next -p <parent_issue_number> --apply --json
```

Branch on exit code:
- **Exit `0` (Claimed)**: read `issue_number`, `parent_issue_number`, `claim_id`,
  `branch`, `worktree_path`, `base_ref`, and any `existing_pr_*` fields; `cd <worktree_path>`.
- **Exit `23` (`NO_ELIGIBLE_TASK`)**: summarize `skips` and exit normally.
- **Exit `24` (`REMOTE_LEASE_CONFLICT`) / other non-zero**: report and stop safely.

### Step 3: Implement, Verify, PR, and Review

Inside `worktree_path`:

1. Follow the repo's `AGENTS.md` and workflow skill (`local-ci-developer`,
   `workflow-template`, etc.). Since `claim --next` already secured the issue,
   worktree, and lease, skip **Step 2** (issue creation) and **Step 2.5**
   (re-claiming) in `local-ci-developer`, running **Step 1** (plan & reviewer)
   and **Step 2.6** onward.
2. Complete TDD, CI, PR targeting `base_ref` (`parent/issue-<N>`), and review.
   - **Rolled-back task (`existing_pr_number` set)**: push fixes to the adopted
     `existing_pr_branch` and finish review on that existing PR (never open a
     duplicate; for orphaned `status:blocked-human-review` PRs, use
     `orchestune agent claim <N> --adopt-pr <PR> --apply`).
3. To edit files outside the declared Footprint before committing, run:

```bash
orchestune agent claim <issue_number> --apply --amend-footprint --add-path <path>
```

### Step 4: Complete & Optional Loop

1. From inside `worktree_path`, finalize via `orchestune agent complete --apply`
   (see `local-ci-developer` [Completion commands](../local-ci-developer/SKILL.md#completion-commands)):

```bash
orchestune agent complete --apply --issue <issue_number> --pr <pr_number> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md
```

2. Stop after **one** task (or Exit `23`) by default. Only loop back to Step 2
   from the primary checkout when the user explicitly requests multiple tasks
   or "until empty" (up to `max_tasks`).
