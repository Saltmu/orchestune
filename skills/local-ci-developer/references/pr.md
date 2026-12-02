# Pull Request Reference (Step 10)

Prepare and submit from the task worktree after local CI passes.

## Description
Copy `.github/pull_request_template.md` to `<session-dir>/pr-body.md` and fill in Acceptance Criteria, Scope Guard,
Walkthrough (with reconciled impact-scope table), Reproducer & Fix Confirmation, Baseline Diff, and Verification Evidence.

## Pre-PR verification (MCP writes)
Re-fetch each file and blob SHA, reconcile against the verified worktree, and inspect the cumulative diff across
commits for missing content, escape errors, or partial/duplicate/unrelated writes before PR creation.

## Base selection and submission
Use the selected GitHub backend from Step 0. Base precedence:
1. Unmerged stacked dependency: its actual branch, even with a parent Issue.
2. Orchestune parent mode (`parent_issue_number` in Footprint/prompt or branched from `parent/issue-{N}`): `parent/issue-{parent_issue_number}`.
3. Independent task: `main` (GitHub Sub-Issue relationship alone does not select parent mode).

Run `gh pr create --base <resolved-base> --title "PR Title" --body-file <session-dir>/pr-body.md` (or MCP
`create_pull_request`). See [worktree.md](worktree.md) for branch naming.

## Post-creation verification
Compare PR head diff and changed files with the worktree and CI target; proceed to Step 11 only after they match.
