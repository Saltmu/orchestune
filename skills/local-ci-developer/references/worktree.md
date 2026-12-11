# Task Claim & Worktree (Step 2.5)

Check `git status`/`git diff` and [Initial Footprint](../SKILL.md#initial-footprint-before-issue-creation-or-claim). If already in the task worktree, go to Step 2.6. Else claim from repo root (never run `git worktree add` or mutate labels):

```bash
orchestune agent claim <issue_number> --apply
```

Interactive overlap warnings may proceed (log overlap; rebase if the other merges first). Enter `<worktree_path>`, run `uv sync`, create `<session-dir>`, migrate `<planning-session-dir>/implementation-plan.md`, and run all work including `orchestune agent complete` here.

## Claim failures and recovery

Follow stderr diagnostics (`already_in_progress` in worktree -> proceed; interrupted -> `--resume <claim_id>`; `existing_claim_unrecovered` -> `--resume`/`--amend-footprint`; conflicts -> resolve first).

## Worktree completion and retention

`orchestune agent complete` keeps the worktree; see [completion & GC](../../../docs/en/operator-completion-lifecycle.md).

### Restart a completed blocked local task

After a human unblocks the Issue, run from primary checkout: `orchestune recover --issue <N>` -> `--apply` ([details](../../../docs/en/operator-completion-lifecycle.md#restarting-a-completed-blocked-local-task)).

## Initial Footprint Procedure

In Step 2, put the first fenced `yaml` block under `## Footprint`:

```yaml
subtask_id: issue-footprint-declaration
description: Declare planned files before claim
footprint:
  - skills/local-ci-developer/SKILL.md
  - tests/test_skill_commands.py
symbols: []
depends_on: []
```

Verify/fix existing Issue YAML before claim. Omit `footprint` (never `footprint: []`) with a reason only when scope is unknown. To resize: [amending footprint](../../../docs/en/operator-completion-lifecycle.md#amending-a-held-footprint-reservation).
