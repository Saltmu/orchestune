# Pull Request Reference (Step 10)

Submit from the task worktree after CI passes.

1. **Body**: Copy `.github/pull_request_template.md` to `<session-dir>/pr-body.md`; fill Acceptance Criteria, Scope Guard, Walkthrough (reconciled impact-scope table), Reproducer & Fix Confirmation, Baseline Diff, Verification Evidence.
2. **MCP writes**: Re-fetch file/blob SHAs and verify cumulative diff against the worktree before PR creation.
3. **Base precedence** (Step 0 backend): (1) unmerged stacked branch, (2) parent mode (`parent_issue_number` / branched from `parent/issue-{N}`) -> `parent/issue-{parent_issue_number}`, (3) independent -> `main` (Sub-Issue alone is not parent mode).
4. **Submit & verify**: `gh pr create --base <resolved-base> --title "PR Title" --body-file <session-dir>/pr-body.md` (or MCP `create_pull_request`). Confirm PR head diff matches worktree before Step 11.
