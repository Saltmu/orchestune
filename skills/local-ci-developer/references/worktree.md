# Task Claim and Worktree Preparation (Step 2.5)

Before claim, inspect `git status`/`git diff` and follow [Initial Footprint](../SKILL.md#initial-footprint-before-issue-creation-or-claim).
If already inside the task worktree, proceed directly to Step 2.6 to reconcile with the held reservation.
Otherwise, claim from the repository root (never manually invoke `git worktree add` or mutate labels directly):
`orchestune claim <issue_number> --apply`

Interactive overlap warnings (`Warning: footprint overlaps issue #<N>`) may proceed; record the overlap and rebase if
the other task merges first (dispatch overlaps are rejected).

## Enter the worktree and start work

Run `cd <worktree_path> && uv sync`, create `<session-dir>`, and migrate `<planning-session-dir>/implementation-plan.md`.
Run all implementation, tests, local CI, PR creation, review, and `orchestune complete` inside this worktree.

## Claim failures and recovery

1. Review stderr diagnostics for the reason and conflicting issues or branches.
2. `already_in_progress` inside the task worktree: proceed in the current worktree.
3. Interrupted claim: resume with `orchestune claim <issue_number> --apply --resume <claim_id>`.
4. `existing_claim_unrecovered`: follow printed next actions (`--resume` or `--amend-footprint`).
5. Unresolved dependencies or conflicts: resolve/wait before retrying.

## Worktree completion and retention

### Restart a completed blocked local task

After a human resolves the blocker and sets the Issue to in-progress, preview and apply from the primary checkout:
`orchestune recover --issue <N> --claim-id <old-claim-id> --reason "blocker resolved" --restart-blocked`

For `--takeover-dispatch`, guardrails, and interruption recovery details, see
[docs/operator-completion-lifecycle.md](../../../docs/en/operator-completion-lifecycle.md#restarting-a-completed-blocked-local-task).
`orchestune complete` preserves the worktree. Before GC, follow [operator completion and GC lifecycle](../../../docs/en/operator-completion-lifecycle.md).

## Initial Footprint Procedure

In Step 1, list expected repository-relative files (including tests/docs). In Step 2, put the first fenced `yaml` block under `## Footprint`:

```yaml
subtask_id: issue-footprint-declaration
description: Declare planned files before claim
footprint:
  - skills/local-ci-developer/SKILL.md
  - tests/test_skill_commands.py
symbols: []
depends_on: []
```

For existing Issues, verify/fix the YAML before claim. Omit `footprint` (never `footprint: []`) with a concrete reason
only when scope is unknown to select a **repository reservation**.
Editing an Issue body does not resize a held reservation; for `--amend-footprint` and `footprint-expansion-required`
procedures, see [docs/operator-completion-lifecycle.md](../../../docs/en/operator-completion-lifecycle.md#amending-a-held-footprint-reservation).
