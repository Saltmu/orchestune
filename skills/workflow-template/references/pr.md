# Pull Request Reference (Step 10)

Prepare and submit from the task worktree after `<CI_ENTRYPOINT>` passes.

1. **PR Body**: Copy the project's PR template to `<session-dir>/pr-body.md` and fill Acceptance Criteria, Scope Guard (YAGNI), Walkthrough, Reproducer & Fix Confirmation ("N/A" for features/minor changes), Baseline Diff, and Verification Evidence (`<CI_ENTRYPOINT>`).
2. **MCP writes**: If files/branches were updated via GitHub MCP tools, re-fetch each file/blob SHA and inspect the cumulative diff against the verified worktree before creating the PR.
3. **Submit** (using the Step 0 backend):
   ```bash
   gh pr create --title "PR Title" --body-file <session-dir>/pr-body.md
   ```
   (Or call GitHub MCP `create_pull_request` / Web UI with `<session-dir>/pr-body.md`.)
4. **Post-creation verification**: Confirm the PR head diff and changed files match the local worktree and tested HEAD before Step 11.
