---
name: "orchestune-dispatch"
description: "Internal follow-up skill invoked by orchestune to schedule and dispatch eligible tasks to local/cloud coding agents."
version: "1.0.0"
category: "Development"
input_schema:
  type: "object"
  properties: {}
output_schema:
  type: "object"
  properties: {}
---

# Orchestune Dispatch Skill

Schedules and dispatches eligible GitHub Issues to local or cloud coding agents
via `orchestune-dispatch`, managing worktrees, integration, and execution
reports.

> [!NOTE]
> **User-Facing Response Language**: Instructions are in English; write all
> user-facing summaries, confirmations, and replies in the user's preferred
> language.

## Trigger Conditions

- Normally loaded by [orchestune](../orchestune/SKILL.md) as an opt-in handoff
  when the user explicitly requests parallel dispatch after provisioning.
- May be invoked directly to re-run or resume dispatch for existing subtask
  Issues (e.g., recovering from a lost state file or verifying a cron rerun).

## Prerequisites & Safety Rules

- `orchestune-dispatch`, `orchestune-dag`, and authenticated `gh` (`gh auth status`)
  must be available.
- **Preview vs. Apply**: mutations (labels, worktrees, agent launches) require
  `--apply`. Default preview skips mutations while writing a report JSON.
- **Targets & Reviewers**: `--dispatch-target` defaults to `auto` (local CLI
  order: `claude` > `agy` > `codex`; `cloud-routine` under GitHub Actions;
  `local` is a dummy no-op). `reviewer-bot` defaults to `auto` from the resolved
  target. See `docs/en/setup.md` and `docs/en/usage/dispatch-and-integration.md`
  for cloud (`cloud-routine`, `codex-cloud`) and `[reviewer_by_target]` config.
- **Routine CLI options**: `-p`/`--parent-issue`, `--apply`, `--dispatch-target`,
  `--max-concurrent`, `--profile`, and `--allow-unsafe-agent-execution` (put
  non-routine settings in `orchestune.toml`).
- **Explicit user confirmations**:
  - Local CLI `--apply` runs require `--allow-unsafe-agent-execution`; confirm
    with the user that the environment is trusted before passing it (preview
    works without it and does not authorize apply).
  - Never pass gate opt-outs (`--child-review-gate off`,
    `--semantic-review-mode`, `--force-integration-review`) without explicit
    user approval.

## Workflow: Scheduled Dispatch Execution

1. **Run preview, then apply** with `-p <parent_issue_number>` (or infer it
   from a `parent/issue-<N>` branch):

   ```bash
   # Preview (no mutations)
   orchestune-dispatch -p <parent_issue_number>

   # Apply (cloud/non-local targets)
   orchestune-dispatch --apply -p <parent_issue_number>

   # Apply on local CLI target (after user confirms trusted environment)
   orchestune-dispatch --apply --allow-unsafe-agent-execution -p <parent_issue_number>
   ```

   Integration into `parent/issue-<N>` enforces a **two-tier review gate**:
   - **Layer 1 (Child review-evidence gate, default `required`)**: checks
     passing review evidence in each child's done Outcome Record; missing
     evidence moves the parent to `status:blocked-human-review`.
   - **Layer 2 (Integration-PR semantic review gate, default `required`)**:
     runs semantic review on multi-task integration PRs (single-child uses
     Fast-Path `fast_path_passed`). Escalations to `status:blocked-human-review`
     can be overridden by a collaborator comment:
     `<!-- orchestune:semantic-review-override:v1 {"attempt_id": "<id>", "head_sha": "<sha>", "reason": "..."} -->`.

2. **Read the report JSON (never parse stdout)**: stdout streams progress, not
   JSON. Human runs read the printed `report saved` path (default
   `.orchestune/reports/dispatch/parent-<N>/<UTC timestamp>-<UUID>/result.json`).
   For machine processing, allocate a fresh unused file via the scratch CLI and
   preserve the exit code:

   ```bash
   session_dir=$(orchestune agent scratch create dispatch-result <parent_issue_number>)
   result_path="$session_dir/dispatch-result.json"
   dispatch_code=0
   ORCHESTUNE_DISPATCH_REPORT_PATH="$result_path" orchestune-dispatch --apply -p <parent_issue_number> || dispatch_code=$?
   if [ -f "$result_path" ]; then jq . "$result_path"; else echo "report not created" >&2; fi
   ```

   ```powershell
   $sessionDir = orchestune agent scratch create dispatch-result <parent_issue_number>
   $resultPath = Join-Path $sessionDir 'dispatch-result.json'
   $env:ORCHESTUNE_DISPATCH_REPORT_PATH = $resultPath
   $saved = $PSNativeCommandUseErrorActionPreference
   try {
       $PSNativeCommandUseErrorActionPreference = $false
       orchestune-dispatch --apply -p <parent_issue_number>
       $dispatchCode = $LASTEXITCODE
   } finally {
       $PSNativeCommandUseErrorActionPreference = $saved
       Remove-Item Env:ORCHESTUNE_DISPATCH_REPORT_PATH
   }
   if (Test-Path -LiteralPath $resultPath -PathType Leaf) { Get-Content -Raw $resultPath | ConvertFrom-Json }
   else { Write-Warning 'report not created' }
   ```

   - **Exit codes**: `0` success, `1` fatal/save failure, `2` retryable or
     arg/config error (nonzero runs may still write a failure report).
   - **Paths & locks**: each rerun needs a fresh path (existing files are
     rejected); do not delete `<result-name>.report.lock` while active.
   - **Statuses**: `planned` = dry-run selection; `launched` = launch committed
     (not task completion); `local` = dummy target.

3. **Self-healing**: if `run_state.json` is lost (e.g., cache eviction), the
   dispatcher reconstructs state from `status:in-progress` Issues and open PR
   head branches.

4. **Return outcomes** (launched tasks, worktree paths, report summary) to
   [orchestune](../orchestune/SKILL.md) for final reporting to the user.
