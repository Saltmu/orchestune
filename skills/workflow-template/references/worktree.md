# Worktree Preparation and Retention (Step 2.5)

Follow [Initial Footprint](../SKILL.md#initial-footprint-before-issue-creation-or-claim) before claim. Inspect `git status --short` and preserve unrelated changes. If already inside the task worktree, proceed there.

## Claim and enter the worktree

From the repository root (never manually create a worktree or rename the assigned branch):

```bash
orchestune agent claim <issue_number> --apply
cd <worktree_path>
<INSTALL_COMMAND>
```

Create `<session-dir>`, write `<session-dir>/implementation-plan.md`, and run all edits, tests, CI, PR, review, and `orchestune agent complete` here.
- Interrupted claim: resume with `orchestune agent claim <issue_number> --apply --resume <claim_id>`.
- Need files outside held reservation: add paths to Issue `footprint` and run `orchestune agent claim <issue_number> --apply --amend-footprint` (dispatcher-launched: `--amend-footprint --add-path <path>...`). On conflict/cloud, run `orchestune agent complete --apply --issue <issue_number> --result blocked --reason footprint-expansion-required`.
- Interactive overlap (`Warning: footprint overlaps issue #<N>`): proceed, record overlap in plan/PR, and rebase if the other task merges first (dispatch overlaps are rejected).

## Completion and retention

Run `orchestune agent complete` from the task worktree. It posts to the Issue and preserves the worktree for Orchestune GC (do not delete the worktree manually).

## Initial Footprint Procedure

In Step 2, place the first fenced `yaml` block under `## Footprint`:

```yaml
subtask_id: <task-slug>
description: <one-line summary of the change>
footprint:
  - <path/to/changed_file>
  - <path/to/test_file>
symbols: []
depends_on: []
```

For existing Issues, verify/fix the YAML before claim and re-fetch to confirm valid YAML. Omit `footprint` (never `footprint: []`) with a concrete reason only when scope is unknown (**repository reservation**). Editing an Issue body does not resize an already-held reservation; use `--amend-footprint` above.
