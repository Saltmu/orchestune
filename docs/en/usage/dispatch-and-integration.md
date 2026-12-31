# Dispatch, Integration & Monitoring

[English](dispatch-and-integration.md) | [日本語](../../ja/usage/dispatch-and-integration.md)

Detailed reference for `orchestune-dispatch`, integration & auto-rebase gates, launch control defaults, and `orchestune status`. Back to [Usage & Command Reference](../usage.md).

---

## 1. Running the Dispatcher (`orchestune dispatch`)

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
| `--parent-issue <int>` / `-p <int>` | - | The parent GitHub Issue number coordinating this plan. Cannot be combined with `--parents`. If both are omitted, inferred from `parent/issue-<N>` when on that branch, otherwise enters automatic EPIC queue mode. |
| `--parents <n1,n2,...>` | - | Comma-separated list of parent EPIC Issue numbers to execute strictly serially in explicit queue mode. Cannot be combined with `-p` / `--parent-issue`. |
| `--apply` | `False` | Choose whether to actually execute actions (worktree setup, API calls) or preview them (dry-run). |
| `--dispatch-target {local,cloud-routine,codex-cloud,claude-cli,agy-cli,codex-cli,grok-cli,auto}` | auto-selected (non-CI: `auto` / GitHub Actions: `cloud-routine`) | Target environment to launch agents. When unspecified, resolved from configuration file or auto-selected from runtime environment (`GITHUB_ACTIONS`). `auto` detects a local CLI on `PATH`. `local` gives the backward-compatible no-op dummy (for tests/dry-runs). |
| `--max-concurrent <int>` | `2` (when unset in config) | Maximum number of subtask agents running concurrently. CLI argument overrides configuration file setting. |
| `--profile <name>` | - | Override the task execution profile (e.g. `balanced`, `fast-code`, `complex-code`, `deep-reasoning`) for this entire run, taking precedence over the profile in task metadata. |
| `--dispatch-profile <name>` | - | Apply an operational dispatch profile defined under `[dispatch_profiles.<name>]` (built-ins: `integrate-loop`, `integrate-once`, `worker-loop`). Independent of `--profile` and can be combined freely. |
| `--child-review-gate {required,off}` | - | Child sub-issue review gate mode (`required` or `off`). When omitted, falls back to config file (`child-review-gate`), env var (`ORCHESTUNE_CHILD_REVIEW_GATE`), or default `required`. `off` skips verification with a warning. See [§2.5](#25-child-review-evidence-gate-and-layer-2-semantic-review-gate). |
| `--final-acceptance-review {advisory,off}` | - | Advisory final-PR acceptance request (default `advisory`); independent of Layer 1/2. See §4.5. |
| `--semantic-review-mode {required,advisory,off}` | - | Layer-2 integration-PR semantic review mode (`required`, `advisory`, or `off`). When omitted, falls back to config file (`semantic-review-mode`), env var (`ORCHESTUNE_SEMANTIC_REVIEW_MODE`), or default `required`. `off` skips verification. See [§2.5](#25-child-review-evidence-gate-and-layer-2-semantic-review-gate). |
| `--force-integration-review` | - | Forces layer-2 integration-PR review even when a single child task qualifies for the Fast-Path. |
| `--allow-unsafe-agent-execution` | `False` | Explicitly permits bypassing approvals and sandboxing (full-permission execution) for local CLIs (`claude-cli`, `agy-cli`, `codex-cli`, `grok-cli`, and when `auto` detects an installed CLI). Required when launching with `--apply`. Preview succeeds without this flag and does not launch an agent. A preview without the flag warns that apply needs it. Preview success does not authorize or guarantee a later apply. For safety, this flag is accepted only via CLI (prohibited in configuration files). `--apply` without this flag fails closed with an error explaining why the target was selected. |

### EPIC Queue Modes (Single Parent, `--parents`, and Auto Queue)

`orchestune dispatch` supports three parent selection modes, resolved in strict priority order:

1. **Both `-p <N>` and `--parents` specified**: Rejected with a configuration error (exit code `2`).
2. **`-p <N>` / `--parent-issue <N>`**: Single-parent mode for `#N`.
3. **`--parents <n1,n2,...>`**: Explicit EPIC queue mode; executes the listed open EPICs strictly serially (skipping already-closed ones).
4. **Both omitted on a `parent/issue-<N>` branch**: Single-parent mode for `#N` (legacy branch inference takes precedence over auto queue).
5. **Both omitted on `main` or any other branch / detached HEAD**: Automatic EPIC queue mode.

#### Auto Queue Discovery, Logs, and `--stop-at-final-pr`

- **Discovery**: Queries open issues labeled `orchestune:epic` first (1 request), falling back to a body-marker search only if none are returned. Within each group, eligible open EPICs are sorted by `priority:high` > `priority:medium` > `priority:low` (default `medium`) and ascending issue number, skipping EPICs with open `blocked_by` dependencies or hold labels (`status:blocked-human-review`, `status:external-lock`, `status:manual-merge-required`).
- **Work in progress** — Eligible EPICs with a `parent/issue-<N>` branch on `origin` come first. Local branches are used only when no `origin` is configured. A failed lookup stops selection. For a started EPIC, `auto_selected=#<N>` includes `in_progress=true`.
- **Dry-run (`--apply` omitted)**: Emits `[orchestune:queue] auto_selected=#<N>` and previews 1 cycle for the top discovered EPIC (or emits `[orchestune:queue] auto_queue_empty exit_code=0` and exits `0` when none are open).
- **Single-shot vs. `--loop`**: Without `--loop`, executes 1 cycle on the top discovered EPIC and exits. With `--loop`, after each EPIC finishes (`parent_closed` / `already_closed`), runs `git fetch origin main` and re-discovers open EPICs so newly filed, reprioritized, or unblocked EPICs are picked up dynamically.
- **Combining with `--stop-at-final-pr`**: Stops as soon as the active EPIC's final PR is ready (`final_pr_ready`). Exits `0` if no trailing eligible EPICs remain, or `3` (`HUMAN_INTERVENTION_REQUIRED`) if another EPIC is waiting so the final PR can be merged before continuing.
- **`[orchestune:queue]` logs**:
  - `[orchestune:queue] auto_selected=#<N>` — top EPIC selected by auto discovery
  - `[orchestune:queue] auto_queue_empty exit_code=0` — no open EPICs found
  - `[orchestune:queue] skipped=#<N> reason=<already_closed|blocked_by_open|hold_label>` — skipped EPIC and reason
  - `[orchestune:queue] active=#<N> (1/<M>) remaining=[...]` — currently running EPIC and remaining eligible queue
  - `[orchestune:queue] completed=#<N> -> next=#<M>` / `rediscovering` — transition to the next EPIC

#### Queue Remote Exclusive Lock & Cloud Run Jobs

In `--apply` mode, both `--parents` and auto queue acquire the queue-wide remote exclusive lock (`refs/orchestune/dispatch-locks/queue`, recording the active parent EPIC number; falling back to local `.dispatch-queue.lock` when `origin` is absent under `dispatch-remote-lock = "auto"`). Dry-runs do not acquire locks.

For unattended Cloud Run Jobs execution without rewriting `-p` on every run:

```bash
# Single-shot per scheduled job invocation (processes 1 cycle of the top unblocked EPIC)
orchestune dispatch --apply --allow-unsafe-agent-execution

# Or continuous loop across multiple EPICs until empty/limit/human intervention
orchestune dispatch --apply --loop --allow-unsafe-agent-execution
```

Configure `dispatch-remote-lock = "required"` in `orchestune.toml` so concurrent Cloud Run Job executions fail closed with exit code `2` on lock contention.

### Local Continuous Loop (`--loop`)

A mode that automatically continues dispatch cycles in a single command until the parent Issue completes, a limit is reached, or human intervention is required.

```bash
orchestune dispatch --apply -p <N> --loop
```

#### Loop Options (Not Configurable at Top Level in `orchestune.toml`; Configurable in `[dispatch_profiles.<name>]`)

| Option | Default | Description |
| :--- | :--- | :--- |
| `--loop` | `False` | Continuously run dispatch cycles until parent completion, limit reached, or human intervention required. |
| `--interval <int>` | - | Seconds to wait between cycles (integer >= 1; default `180`). |
| `--max-cycles <int>` | - | Maximum number of cycles to run (integer >= 1; default unlimited / `None`). |
| `--max-duration-seconds <int>` | - | Maximum runtime in seconds (integer >= 1; default `28800` = 8 hours). |
| `--max-consecutive-errors <int>` | - | Maximum consecutive cycle errors allowed (integer >= 1; default `3`). |
| `--bell` | `False` | Ring the terminal bell (`\a`) on exit. |
| `--stop-at-final-pr` | `False` | Stop as soon as the final integration PR is ready (`final_pr_ready`) instead of waiting for parent close (`parent_closed` / `already_closed`). |

#### Fail-Closed Constraints

- `--loop` (or a `--dispatch-profile` with `loop = true`) requires `--apply` (dry-run is not allowed). For read-only monitoring, use `orchestune status -p <N> --watch` or `orchestune status -p <N> --dispatch-report <path>`.
- `--interval`, `--max-cycles`, `--max-duration-seconds`, `--max-consecutive-errors`, `--bell`, and `--stop-at-final-pr` cannot be used without `--loop` or a profile with `loop = true`.
- The `ORCHESTUNE_DISPATCH_REPORT_PATH` environment variable cannot be used with `--loop` (or a profile with `loop = true`).

#### Monitoring & Status Commands

- Real-time parent Issue / worktree monitoring: `orchestune status -p <N> --watch` (or `orchestune status --watch` for all worktrees)
- Saved-report parent integration status: `orchestune status -p <N> --dispatch-report <result.json>` (`--dispatch-report` and `--watch` cannot be used together)
- Detailed blocked tasks: `orchestune status -p <N> --detail`

#### Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Parent Issue completed (`parent_closed` / `already_closed`, `final_pr_ready` when `--stop-at-final-pr` is specified with no trailing EPICs, or `auto_queue_empty` when no open EPICs remain) |
| `1` | Authentication error (stops immediately on `ForgeAuthError`) or consecutive error limit reached (`--max-consecutive-errors`) |
| `2` | Invalid configuration/arguments, non-parent Issue target (child Issue, standalone Issue with 0 children, or nonexistent Issue), remote exclusive lock (`refs/orchestune/dispatch-locks/parent-issue-{N}` or `refs/orchestune/dispatch-locks/queue`) contention / network failure / permission error (`DENIED` / `FAILED`) / corrupt payload (`CORRUPT`) / takeover detected on renew (`OWNER_MISMATCH` / `ALREADY_ABSENT`, Fail-Closed), or local `.dispatch-loop.lock` / `.dispatch-queue.lock` contention |
| `3` | Human intervention required (`final_pr_conflict` / `unsafe_final_pr` / 0 child Issues / 0 runnable or active tasks with only blocked/human-intervention tasks remaining / all open EPICs blocked in auto queue / `--stop-at-final-pr` stopped with trailing EPICs remaining) |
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
| `ci-evidence-source` | `"local"` | CI evidence source accepted by `orchestune agent complete` (`"local"`, `"remote"`, `"local-or-remote"`, `"local-fast-and-remote"`). `"local-fast-and-remote"` accepts local `fast` evidence only when remote Required Checks (`full`) also pass during `orchestune agent complete` (falling back fail-closed to local `full` when offline or remote checks are unavailable; child PRs targeting `parent/**` without Branch Protection require explicit `required-ci-checks`). |
| `required-ci-checks` | `[]` | List of non-empty remote CI check names required by `orchestune agent complete` when `ci-evidence-source` is `"remote"`, `"local-or-remote"`, or `"local-fast-and-remote"`. Allows explicit check enforcement even on `parent/**` child PRs without Branch Protection. |
| `child-review-gate` | `"required"` | Child sub-issue review gate mode (`"required"`, `"off"`). Verifies review evidence (`verdict=pass`, SHA match) before merging to parent branch. `"off"` skips verification with a warning. |
| `final-acceptance-review` | `"advisory"` | One request per final PR/head, posted after that head's CI has finished; `"off"` disables it. CLI > TOML > `ORCHESTUNE_FINAL_ACCEPTANCE_REVIEW` > default. |
| `semantic-review-mode` | `"required"` | Layer-2 integration-PR semantic review mode (`"required"`, `"advisory"`, `"off"`). Default is `"required"`. |
| `stale-read-gate` | `"advisory"` | Compares recorded reads with integration changes (`"advisory"`, `"required"`, `"off"`). `required` is allowed only when Layer-2 review is required and enabled. |
| `max-active-epics` | `1` | Maximum concurrently active EPICs (integer `>= 1`). Values `>= 2` require `stale-read-gate = "required"`, enabled Layer-2 review, C6a/C6b/C7/C8b readiness, legacy path exclusion, and reconciled state. Protocol/generation mismatches and terminal-local relaxations are rejected under shared management. |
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
| `semantic-attempt-timeout-seconds` | `7200` | Timeout for the entire integration attempt across all rounds, fixes, and CI in seconds (default: 2 hours). Escalates unless eligible for the one-time recovery below. |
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
| `dispatch-remote-lock` | `"auto"` | Dispatcher remote exclusive lock mode (`"auto"` \| `"required"` \| `"off"`) backed by Git ref CAS (`refs/orchestune/dispatch-locks/parent-issue-{N}`, or `refs/orchestune/dispatch-locks/queue` in `--parents`/auto queue mode). `"auto"` uses the remote lock whenever `origin` exists and falls back to local `.dispatch-loop.lock` only when `origin` is absent; `"required"` enforces remote locking (recommended for Cloud Run Jobs / GitHub Actions) and fails closed with exit code `2` if `origin` is missing or any remote lock error occurs; `"off"` disables remote locking and uses `.dispatch-loop.lock` only. Not acquired during dry-run (`--apply` omitted). |
| `dispatch-lock-ttl-seconds` | `900` | TTL in seconds for the Dispatcher remote exclusive lock (integer >= `60`). Automatically renewed at phase boundaries and cycle starts (and via background heartbeat during long phases) whenever remaining TTL drops below `ttl_seconds / 2`; on renew failure or takeover detection, exits Fail-Closed with code `2`. Not acquired or renewed during dry-run. |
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

**Interrupted remote CI after an integration fix.** On the current parent's `integration/temp-parent-issue-<parent>-<12 hex digits>` branch, if all failing required checks are check runs marked `cancelled`, `timed_out`, or `stale`, Layer 2 waits within the existing deadline without requesting a code fix. Rerun the affected jobs in GitHub Actions. No rerun is started automatically. Required checks must pass on the same HEAD. A mixed result containing a normal failure, child PR checks, and final parent PR checks retain their existing behavior.

When the PR head differs from the saved record, `review retry` and `review override` read the attempt once more. They stop if a trusted record for the same head is unavailable or the target changes before posting. Inspect it with `orchestune review status --pr <number>`.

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
orchestune review resolve-bot --target codex-cli
orchestune review resolve-bot --target grok-cli --override skip
orchestune review resolve-bot --target codex-cli --json
```

### Dispatch Operational Profiles (`--dispatch-profile` / `[dispatch_profiles.*]`)

Bundle commonly used operational flags under `[dispatch_profiles.<name>]` in `orchestune.toml` (or `[tool.orchestune.dispatch_profiles.*]` in `pyproject.toml`) and invoke them with `--dispatch-profile <name>`. There is no automatic profile selection and no negation flags (such as `--no-loop`). Operational dispatch profiles are independent of task execution profiles (`--profile` / `[execution_profiles.*]`, which select model and `reasoning_effort`) and can be combined freely.

#### Built-In Profiles (Available Without TOML Definitions)

| Profile Name | Built-In Values | Notes |
| :--- | :--- | :--- |
| `integrate-loop` | `integrate_only = true`, `loop = true` | Alone does not pin `dispatch_target` (falls back to top-level config or environment default). |
| `integrate-once` | `integrate_only = true` | Runs a single integration-only cycle. |
| `worker-loop` | `loop = true` | Runs normal worker + integration cycles in a loop (requires `--apply`). |

#### Allowed Keys (9 Total) and Prohibited Keys

Both `snake_case` and `kebab-case` keys are accepted inside `[dispatch_profiles.<name>]` (duplicate aliases in the same table are rejected).

- **Allowed keys (9)**: `integrate_only` (bool), `dispatch_target` (str: `local`, `cloud-routine`, `codex-cloud`, `claude-cli`, `agy-cli`, `codex-cli`, `grok-cli`, `auto`), `loop` (bool), `interval` (integer >= 1; default `180` when loop is active), `max_cycles` (integer >= 1), `max_duration_seconds` (integer >= 1), `max_consecutive_errors` (integer >= 1), `bell` (bool), and `stop_at_final_pr` (bool).
- **Prohibited keys (CLI-only, fail-closed)**: `apply` and `allow_unsafe_agent_execution` (`allow-unsafe-agent-execution`) are prohibited inside profiles for safety (`ConfigError`). `allow_unsafe_agent_execution` is also prohibited at the top level of the TOML file. A top-level `apply`, however, is accepted for compatibility with existing configurations but is not used as execution permission (`--apply` must still be passed explicitly). Unknown keys outside the 9 allowed keys are also rejected.

#### Field-Level Merge Rules and Precedence

- **Field-level merge**: Defining `[dispatch_profiles.<name>]` with the same name as a built-in profile merges only the specified fields onto that built-in profile.
- **No disabling `integrate_only`**: When a built-in profile or top-level configuration sets `integrate_only = true`, a profile cannot override it to `false` (`ConfigError`).
- **Precedence**:
  - `dispatch_target`: CLI `--dispatch-target` > profile > top-level `dispatch-target` > environment default (`cloud-routine` in GitHub Actions, otherwise `auto`).
  - Loop options (`loop`, `interval`, `max_cycles`, `max_duration_seconds`, `max_consecutive_errors`, `bell`, `stop_at_final_pr`): CLI flags > profile > loop defaults (`interval = 180`).
  - `integrate_only`: enabled if any of CLI `--integrate-only`, profile, or top-level config sets `true`.
- **`orchestune doctor` integration**: `orchestune doctor` inspects `orchestune dispatch --dispatch-profile <name>` invocations in workflow files (`.github/workflows/*.yml`) and resolves/validates `dispatch_target` using the same precedence.

```toml
# Example 1: Override only `dispatch_target` on built-in `integrate-loop`
# (preserves `integrate_only = true` and `loop = true`; keeps the 180s interval default)
[dispatch_profiles.integrate-loop]
dispatch_target = "claude-cli"

# Example 2: Custom profile explicitly setting `interval = 60` to override the 180s default
[dispatch_profiles.fast-worker]
dispatch_target = "codex-cli"
loop = true
interval = 60
max_cycles = 20
stop_at_final_pr = true
```

---

## 2. Integration & Auto-Rebase

The `orchestune-dispatch` command **handles both dispatching new tasks and integrating completed ones.**

### 2.1 The Common Integration Cycle

1. Once an agent completes a task, opens a pull request (PR), and the issue is labeled `status:done`, the dispatcher (Integrator) detects it.
2. The Integrator creates a temporary integration branch from the base branch (see below), merges the completed child branches into it one by one, and runs the local CI (`./scripts/local-ci.sh` by default).
3. If CI passes, it pushes the temporary integration branch to `origin` and creates (or reuses) an integration PR targeting the base branch.
4. Child issues that were included in the integration are labeled `integration:included`.

The required `--parent-issue` selects the parent branch and temporary integration branch:

| `--parent-issue` | Base branch | Temporary integration branch |
| :--- | :--- | :--- |
| `N` | `origin/parent/issue-{N}` | `integration/temp-parent-issue-{N}` |

### 2.2 Two-tier integration via a parent branch

Integration is two-tiered: "child branches → parent branch" and "parent branch → main".

1. **Child branches → parent branch (automatic)**: Child PRs are automatically integrated into the `parent/issue-{N}` branch. Once the integration PR passes CI it is auto-merged without waiting for human approval, and the corresponding child issues are closed automatically. The individual child PRs opened by agents therefore do not need to be merged by a human; they remain as a review record.
   - If the auto-merge fails (branch protection, permissions, and so on), a comment is posted on the affected issues and the merge is retried automatically on the next dispatch cycle.
2. **Parent branch → main (merged by a human)**: Once every child issue under the parent is closed, a final integration PR from `parent/issue-{N}` to `main` is prepared automatically. **Deciding whether to merge that final PR, and performing the merge, is always done by a human.** When the final PR's merge is detected, the parent issue is closed automatically.
   - Before preparing the final PR, Orchestune probes `origin/main` against `parent/issue-{N}` using a dry merge-tree check. If merge conflicts are detected, Orchestune halts final PR creation and acceptance review, posts a conflict notification listing the conflicting files to the parent issue, and reports `final_pr_conflict`. Once the conflicts are resolved by merging `main` into the parent branch, the resolution is detected and final PR creation resumes automatically.

### 2.3 Auto-Rebase

Downstream dependent task branches are rebased automatically depending on the state of the tasks they depend on. The rebase target is **the branch of the dependency whose PR has already passed CI** (stacking), not "the latest main". No auto-rebase happens when the dependency cannot be narrowed down to a single branch, or when the dependency has not passed CI yet.

### 2.4 Issue ↔ PR link notices

GitHub's `Closes #N` auto-linking and the "Development" sidebar on an issue only work when the PR targets the default branch (`main`). Under the parent-branch workflow that leaves a child issue with no visible trace of the PR that implemented it, so Orchestune fills the gap with comments:

1. **When a PR is opened**: once the dispatcher sees an open PR, it posts a "PR #XXX has been opened" notice on the corresponding child issue. The target issue is resolved both from the PR's `Closes #N` references and from the head branch name (`task/issue-{N}-{subtask_id}`), so PRs opened by the agent itself are announced through the same path. A notice is posted **only when the PR's base is exactly that issue's own parent branch** (`parent/issue-{parent_issue_number}`), so a PR targeting a different parent branch that merely references the issue is ignored. The PR's head must also live in the upstream repository: PRs from forks, and any PR whose head origin cannot be confirmed, are skipped so that a third party cannot post an authoritative-looking notice on someone else's issue.
2. **When a PR is merged**: when the Integrator merges the integration PR into the parent branch and closes the child issue, it posts a "PR #XXX has been merged into the parent branch" completion notice *just before* closing. The notice is deliberately not folded into the closing comment: if only the close fails, the retry on the next cycle can no longer recover the integration PR number, and the link would be lost for good.

Both comments embed a `<!-- orchestune:pr-link:{created|merged}:{pr_number} -->` marker. Orchestune verifies not only the marker string itself, but also that its author is trusted — either matching the runner's self identity (via `GET /user`) or holding repository collaborator permissions (`triage`, `push`, `maintain`, or `admin`) ([Issue #686](https://github.com/Saltmu/orchestune/issues/686)).
If a candidate marker originates from an untrusted third party, if author/permission verification cannot be resolved due to API failures (`UNKNOWN`), or if posting the notice comment fails, issue closing is safely deferred to the next cycle (fallback inclusion in the closing comment has been removed). Because the integration PR number is durably stored in the integration receipt, subsequent retry cycles safely recover the link before closing.

---

<a id="45-child-review-evidence-gate"></a>
### 2.5 Child review-evidence gate and Layer-2 semantic review gate

Orchestune uses a two-tier review gate architecture for integrating child tasks into the parent branch (`parent/issue-{N}`):

- **Layer 1 (Child review-evidence gate)**: Before the Integrator builds an integration temporary branch, it verifies that every merged child has passing review evidence (`verdict=pass`, matching HEAD SHA) (default: `required`).
- **Layer 2 (Integration-PR semantic review gate)**: Advances a multi-round review and fix loop (review acquisition → judgment & fix job → promotion with claim → local CI → re-review) on multi-task integration PRs (default: `required`). When only a single child task is being merged and passed Layer 1, the single-task Fast-Path (`fast_path_passed`) bypasses Layer-2 review and integrates immediately (can be forced with `--force-integration-review`). For full architectural details, see [architecture/integration.md](../architecture/integration.md).
  > [!NOTE]
  > Under `semantic_review_mode = "required"`, Integrator Layer-2 gating applies across all dispatch targets (cloud and local) and environment settings. The Runner advances the Layer-2 review/fix loop, and the Integrator blocks parent branch finalization until Layer-2 review completes (`passed` or `skipped_by_human`).

**Multiple reviewed children.** On an intermediate integration PR, the fast path requires mandatory child review, a passing completion record and matching reviewed SHA for every child, and a complete, fresh read report. Every child must descend from the parent base and be included in the integration HEAD. Their changed paths must be disjoint and the combined changes must exactly match the integration diff, including file modes and object IDs. Missing evidence or `--force-integration-review` keeps Layer 2 mandatory. Required CI and final parent acceptance remain in force.

**Recovery after a long interruption.** With remote CI, if both the attempt and phase deadlines have elapsed on the same intermediate PR, the runner renews the wait once for pending CI or a completed review on the same HEAD. It preserves the original start time, round and fix budget. An existing deadline renewal, manual skip, restart or escalation excludes this recovery.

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
orchestune agent complete --apply --issue 123 --pr 456 --result done --reviewer codex \
  --review-reply .orchestune/tmp/task-123/review-reply.md \
  --read-evidence .orchestune/tmp/task-123/read-evidence.json
```

**Local CLI and Subagent Review Backends (`review-backend`)**

When GitHub App review is unavailable or `review-backend` is set to `"local-cli"`, `"subagent"`, or `"auto"` (falling back on `wait_for_review.py` Exit 20 or Exit 21; fallback is prohibited on Exit 2, 11, 12, or 30), run the review locally and pass `--local-review-evidence` to `orchestune agent complete`:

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
  orchestune agent complete --apply --issue 123 --pr 456 --result done --reviewer <codex|subagent> \
    --review-reply .orchestune/tmp/task-123/review-reply.md \
    --local-review-evidence .orchestune/tmp/task-123/local-review-evidence.json
  ```

Both `orchestune review local` and `orchestune review record-subagent` bind `reviewed_head_sha` and `diff_digest` to the PR HEAD in the local JSON artifact. If a fix commit advances HEAD, re-run the review and regenerate the evidence before calling `orchestune agent complete`.

After a rebase or push changes the HEAD, do not rebind old evidence: review the new HEAD and regenerate evidence for it. When the gate reports `unknown`, inspect the checkpoint, Issue Outcome, snapshot, and corresponding Git objects. Before enabling `required` on an existing parent, verify that snapshots can be rebuilt from receipts and Outcomes for integrated children. Keep the mode at `advisory` while history is incomplete; never treat `unknown` as no reads.

**Two levels of explicit human skip**

1. **Entire run skip**: Specifying `--semantic-review-mode off` (or config key `semantic-review-mode = "off"`, env var `ORCHESTUNE_SEMANTIC_REVIEW_MODE=off`) skips Layer-2 review for all integration PRs in the run.
2. **Per-attempt human override**: On an integration PR in `status:blocked-human-review` or `escalated` state, a collaborator can post an override comment with a valid JSON payload (`<!-- orchestune:semantic-review-override:v1 {"attempt_id": "<attempt_id>", "head_sha": "<head_sha>", "reason": "..."} -->`) to transition the attempt to `skipped_by_human` and safely resume integration.

**Layer-1 actor responsibilities**

| Actor | Responsibility |
| :--- | :--- |
| Development skill (review loop, Step 11) | In interactive mode, runs `orchestune review resolve-bot` right after the start request (before claim) and records the printed reviewer; after the PR is created, runs the review on the child PR with that recorded value. Later rounds inherit the posted trigger and do not switch because config was reread. Records an LLM judgment (`adopt` / `decline` / `already_addressed` / `needs_information` / `duplicate`) for every finding in a judgment table. |
| `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <file>` | Re-acquires the PR's review state and checks that the table covers every current finding, that none is `unresolved`, that a `needs_information` or required (`adopt`) `deferred` row appears only in the final round (round >= `MAX_REVIEW_ROUNDS`, 5) and whose `evidence` names an OPEN follow-up Issue of this repository (never a PR, a closed Issue, another repository or the task itself; a lookup failure is `evidence_missing`), counted as `required_deferred`, and that the review target SHA equals the PR head and the local HEAD. It saves `verdict`, `reviewed_head_sha` and the judgment digest in the done Outcome Record. On any mismatch it rejects the completion (`review_evidence_invalid`, `review_head_mismatch` or `evidence_missing`) and posts nothing. `skip` is recorded as `verdict=skipped`, never as a pass. |
| Integrator | Only verifies the saved evidence; it never runs a review. |

**Pass condition (per child)**: the child Issue's latest Outcome Record has `result=done` and `verdict=pass`, its `head_sha` equals the commit SHA about to be merged, and `reviewed_head_sha` either equals that SHA or qualifies as a post-limit follow-up (`rounds >= 5`, non-null `reviewed_head_sha`, and valid `post_limit_followup_issue` created via `--post-limit-followup <N>`). A rebase or push after the review normally changes that SHA and requires re-review.

**When the gate stops the integration**: the parent branch is not updated, no child Issue is closed, no child branch is deleted, and the **parent Issue** moves to `status:blocked-human-review` with one comment (marker `<!-- orchestune:child-review-gate digest=… -->`) listing each child and its reason. The same failure set is not commented again on later cycles; the label is only restored if it is missing. The gate is re-evaluated on every integration cycle, so once the evidence is fixed the same integration proceeds. The gate does not remove the parent's `status:blocked-human-review` itself (see [status-labels.md](../status-labels.md)).

| Reason | Meaning | How to resume |
| :--- | :--- | :--- |
| `legacy` | The Outcome has no review evidence (it was recorded before the gate existed) | See “Resuming” below |
| `skipped` | The review was explicitly skipped | See “Resuming” below |
| `not_pass` | `verdict` is not `pass`, or `result` is not `done` | Resolve the findings so the review passes, then see “Resuming” |
| `sha_mismatch` | The child head moved after `complete` (rebase or push) | Review the new head, then see “Resuming” |
| `absent` | The child Issue has no Outcome Record | Run `orchestune agent complete` for the child |
| `lookup_unknown` | Reading the child Issue's comments failed (e.g. API error) | Re-run dispatch; no action on the child |
| `integration_evidence_missing` | The integration proof or the child mapping is missing | Restore the integration evidence and re-run |

**Resuming**

- **Before the completion is handed off** (`complete` was rejected, so nothing was posted): fix the cause (review the current head again, complete the judgment table), then re-run `orchestune agent complete`. The evidence is then recorded and the next cycle integrates the child.
- **After a completion was already handed off with insufficient evidence** (`legacy`, `skipped`, `not_pass`, `sha_mismatch`): re-running `complete` in the same claim cannot add or replace evidence. The same request only replays the stored result, and a request with different review arguments is rejected with `request_fingerprint_mismatch`. Resume by explicitly turning the gate off (below) for the run that must proceed. This verifies nothing for **every** child in that run, so use it only for children you accept without review evidence.
- **Clearing the parent label (both paths)**: the gate never removes the parent Issue's `status:blocked-human-review`, so remove it yourself once the evidence is corrected or accepted. Doing so before the re-run is safe: if the gate stops the integration again, it restores the label without posting the same comment twice. Otherwise remove it after the integration succeeds, before the parent Issue is closed.

**Settings**: `--child-review-gate {required,off}`, the `child-review-gate` configuration key and `ORCHESTUNE_CHILD_REVIEW_GATE`; the default is `required`. `off` skips the verification for all children in the run and prints a warning. It is an explicit opt-out, never selected automatically.

**Migration**: Outcome Records posted before this gate have no review evidence and stop as `legacy`. During the migration period either (a) set `off` explicitly until the in-flight children are integrated, or (b) accept the stop and, for children that have not yet been handed off, review on the child PR and run `orchestune agent complete` again; for children already handed off, use (a). Return to `required` once the legacy children are integrated.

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

### 2.6 Bounded integration execution and timeout recovery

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

---

## 3. Launch control defaults and migration (#1154)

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

---

## 4. Dispatch status (`orchestune status`)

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

---

## 5. Blocked-human-review triage (`orchestune status --detail`)

`orchestune status --detail` (`-d`) classifies known markers on comments of open issues labeled `status:blocked-human-review` and shows recommended next commands. It is read-only. It does not change issues, labels, or comments.

```bash
orchestune status --detail
orchestune status -d -p 100
orchestune status --json
orchestune status -p 100 --json
```

When `-p` (`--parent-issue`) is given, `--detail` appends the triage table to the parent dashboard. Without `-p`, `--detail` runs cross-repository triage for all open `status:blocked-human-review` issues after the active worktrees summary. `--json` outputs a JSON object with `totals` (category counts) and `issues` (per-issue triage entries and recommended commands). `--detail` and `--json` cannot be combined with `--watch` or `--dispatch-report`. A failed list or comment read, a comment body of the wrong type, or a list that reaches 1,000 issues exits 1.
