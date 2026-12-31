# Setup Guide

[English](setup.md) | [日本語](../ja/setup.md)

> **Documentation Layers**: [Quickstart](quickstart.md) (try in 5 minutes) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | **Reference** (**Setup Guide (you are here)** / [Usage & Command Reference](usage.md))

This guide covers installing Orchestune, registering skills with AI assistants, and configuring cloud execution environments, local CLIs, and scheduled GitHub Actions runs.

---

## 0. Prerequisites

Orchestune assumes an agent implements according to a standard development workflow and that child tasks passing CI and the child review-evidence gate (enabled by default) are integrated automatically. Confirm these prerequisites before adopting Orchestune:

1. **(a) A discipline file or workflow skill defining the agent's development workflow**: Provide `AGENTS.md` / `CLAUDE.md` or a custom development skill. If neither exists, `orchestune skills install --target all --scope project` (§2) installs `workflow-template` automatically; if existing docs lack `orchestune agent complete`, Orchestune preserves them and proposes the missing steps.
2. **(b) A quality gate (CI) thorough enough for automatic merging**: There is no human review gate per child task. The default `child-review-gate = "required"` checks `verdict=pass` review evidence matching the merge SHA (see [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate) and [Architecture & Design](architecture.md)), but mechanical correctness relies on CI — smoke tests alone are insufficient.
3. **(c) `ci-command` set to your repository's CI entrypoint**: Configure `ci-command = "make ci"` in `orchestune.toml` (top level) or `pyproject.toml` (`[tool.orchestune]`); there is no `--ci-command` CLI option. When unset, platform defaults apply only if `scripts/local-ci.sh` (POSIX) or `scripts/local-ci.ps1` (Windows) exists; otherwise apply dispatch exits `2`. On Windows, use forward slashes (`"./scripts/local-ci.ps1"`) or an array (`["powershell", "-File", ".\\scripts\\local-ci.ps1"]`). `orchestune agent complete` reads the primary checkout's setting, runs it in the worktree, and records clean-worktree evidence.

Check readiness in one command with `orchestune doctor --execution-mode local` (add `--online` for GitHub auth). To skip only the `orchestune-readiness` pre-flight check, set `skip-readiness-check = true` (default: `false`); `doctor` and dispatch preflight remain active.

### Creating and Editing the Configuration File

Keep `orchestune.toml` out of Git (it may contain local targets or credentials) and publish shared defaults via `orchestune.toml.example`.

- **Interactive Wizard (Recommended)**:
  ```bash
  orchestune config init                              # Create (migrates [tool.orchestune] from pyproject.toml)
  orchestune config edit                              # Edit existing configuration
  orchestune config init --project-dir /path/to/repo  # Specify target directory
  ```
  Once saved, `orchestune.toml` takes precedence over `pyproject.toml`. Saves use `.orchestune/config-write.lock`, create `orchestune.toml.bak.<UTC>.<uuid>` before atomic replacement, exit `3` on concurrent edit conflicts, and exit `130` on `Ctrl+C`.
- **Manual Copy**:
  ```bash
  cp orchestune.toml.example orchestune.toml
  ```
  ```toml
  ci-command = "make ci"
  ```

### Stale-Read Gate

`stale-read-gate` compares Git-tracked file reads recorded at completion against integration changes. `advisory` (default) reports candidates and coverage gaps without blocking integration; `off` skips detection; `required` (valid only with `semantic-review-mode = "required"` and Layer-2 review) blocks parent updates on unknown inputs, incomplete coverage, or unresolved candidates.

```toml
stale-read-gate = "advisory" # advisory / required / off
```

Before switching an existing parent to `required`, verify snapshots can be rebuilt from prior integration receipts and Outcomes (missing history stays `unknown`). See [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate) for procedures and `complete --read-evidence` format.

### Multi-EPIC Configuration Contract (`max-active-epics`)

`max-active-epics` limits how many EPICs may be active concurrently (integer `>= 1`, default: `1`). When omitted or set to `1` outside shared multi-EPIC management, the existing serial behavior and `stale-read-gate = "advisory"` default remain unchanged. Exceeding `max-concurrent` is not an error on its own (Worker concurrency is bounded separately).

```toml
# max-active-epics = 1 # integer >= 1; values >= 2 require safety checks and capabilities
```

Enabling `max-active-epics >= 2` is fail-closed before any Worker starts (no silent serial fallback and no warning-only bypass) and requires:

- `stale-read-gate = "required"`, `semantic-review-mode = "required"`, and Layer-2 semantic review enabled (`ORCHESTUNE_SEMANTIC_REVIEW != "0"`)
- Verified C6a (`SUPPORTED`), C6b, C7, and C8b capabilities (parallel execution remains disabled until C8b lands)
- Excluded legacy/serial client paths (§4.6) and reconciled existing leases/pending reflections
- Matching shared control state (mode, reservation protocol generation, config generation, limits, and `stale_read_gate`); terminal-local relaxation, old protocols, and generation mismatches are rejected

Reverting to serial stops new allocations first and only advances the shared generation once unconfirmed reservations, pending/unknown reflections, unconfirmed evidence, unresolved conflicts, and ownership records are preserved and reconciled.

---

## 1. Installation

GitHub integration requires Python 3.12+, uv, and an authenticated GitHub CLI (`gh auth status`). Local execution (`orchestune local`) needs none of these (see [Local Execution Setup](#local-execution-setup)).

### GitHub Authentication and Token Requirements

- Authenticate as a user via `gh auth login` or a PAT so Orchestune can verify trusted PR notice senders via `GET /user` and repository collaborators.
- `GITHUB_TOKEN` or GitHub App tokens cannot call `GET /user`, causing `identity_unresolved` (degraded mode) that defers notice confirmation and issue closure.
- **Required scopes**: `repo` (issues, PRs, push, merge) and `read:org` (verifying collaborators on organization repos).

### Using Orchestune in a Separate Project

```bash
uv tool install "orchestune==<RELEASE_VERSION>"   # Recommended
# Or: pipx install "orchestune==<RELEASE_VERSION>" / uv add --dev orchestune
```

Windows (NT/10/11) is supported natively (`msvcrt` locking, `.\scripts\setup-git-hooks.ps1`, `.\scripts\local-ci.ps1`; see [CONTRIBUTING.md](../../CONTRIBUTING.md)).

### Automated Setup for 2-CPU Linux VMs (`scripts/setup-vm-env.sh`)

```bash
./scripts/setup-vm-env.sh              # Idempotently verify and install dependencies
./scripts/setup-vm-env.sh --check-only # Read-only check (0 if ready, 1 if missing)
```

Verifies/installs `uv sync`, SHA-256-verified Node.js (matching `package.json` `engines.node`), Quint (`./scripts/quint-check.sh`), Git pre-commit hook and `gitleaks` (`./scripts/setup-git-hooks.sh`), and `gh` auth status. Overridable via `ORCHESTUNE_NODE_VERSION` (default `v24.21.0`), `ORCHESTUNE_NODE_DIST_BASE`, `ORCHESTUNE_NODE_LIB_DIR`, and `ORCHESTUNE_NODE_BIN_DIR`.

---

## 2. Installing and Managing Skills for AI Assistants

Run `orchestune skills install --target all --scope project` from the target repository root to install standard skills (`orchestune`, `orchestune-provision`, `orchestune-dispatch`, `orchestune-worker`, `orchestune-readiness`):

| Assistant | Project scope | User scope |
| :--- | :--- | :--- |
| **Codex CLI** | `.agents/skills/` | `~/.agents/skills/` |
| **Antigravity IDE** | `.agents/skills/` | `~/.gemini/config/skills/` |
| **Antigravity CLI** | `.agents/skills/` | `~/.gemini/antigravity-cli/skills/` |
| **Claude Code** | `.claude/skills/` | `~/.claude/skills/` |
| **Grok CLI** | `.grok/skills/` | `~/.grok/skills/` |

> [!NOTE]
> Codex and Antigravity IDE/CLI share `.agents/skills/` at project scope (automatically deduplicated). Grok CLI also reads `~/.agents/skills/` and Claude Code skills; pass `--target grok` to install for Grok only.

### Installing Skills (`orchestune skills install`)

```bash
orchestune skills install --target all --scope project --dry-run  # Preview
orchestune skills install --target all --scope project            # Project-scoped (recommended for teams)
orchestune skills install --target all --scope user               # User-global
orchestune skills install --target codex --scope project          # Single target
```

Project-scoped skills can be committed to Git (keep `.orchestune-installer/` gitignored).

- **Automatic `workflow-template` onboarding**: Under `--scope project`, if no discipline file (`AGENTS.md` / `CLAUDE.md` / `.agents/AGENTS.md`) or custom development skill exists, `workflow-template` is installed automatically. Existing files lacking `orchestune agent complete` are preserved with a merge proposal (`--with-workflow-skill` / `--no-workflow-skill` to override; disallowed with `--scope user`).

### Managing, Inspecting, and Scratch Directories

```bash
orchestune skills status --target all --scope project
orchestune skills update --target all --scope project
orchestune skills uninstall --target all --scope project
orchestune skills doctor --target all --scope project --offline
```

> [!TIP]
> Migrate legacy symlinks/copies with `orchestune skills install --target all --scope user --migrate-legacy`.

Create temporary planning/review scratch directories with `orchestune agent scratch create plan <issue_or_task>` (verifies `.orchestune/tmp/` is gitignored and prints the path).

---

## 3. Setting Up a Claude Code Cloud Routine

> [!NOTE]
> In GitHub Actions (`GITHUB_ACTIONS=true`), omitting `--dispatch-target` automatically selects `cloud-routine`.

> [!IMPORTANT]
> The dispatcher pushes task branches to `origin` before firing a routine, so the workflow's git credential requires **`contents: write`** (`contents: read` fails with `status:blocked`).

1. Create a routine at [claude.ai/code/routines](https://claude.ai/code/routines) ("New routine"; minimal prompt is fine).
2. Add the target GitHub repository under "Repositories", add an **API** trigger, and save.
3. Copy `routine_id` from the URL (`.../routines/<routine_id>/fire`) and click "Generate token".
4. Configure environment variables (or Actions Secrets):
   ```bash
   export ORCHESTUNE_ROUTINE_ID="<routine_id>"
   export ORCHESTUNE_ROUTINE_TOKEN="<token>"
   ```

> [!NOTE]
> `cloud-routine` automatically uses the `claude/issue-<issue_number>-<subtask_id>` branch prefix to satisfy routine push restrictions.

---

## 4. Setting Up Codex Cloud

`--dispatch-target codex-cloud` submits subtasks to Codex Cloud via the Codex CLI.

1. Connect the repository and create an environment in [Codex Cloud](https://chatgpt.com/codex).
2. Authenticate the local `codex` CLI with the same ChatGPT account.
3. Pass the environment ID via env var or CLI flag:
   ```bash
   export ORCHESTUNE_CODEX_CLOUD_ENV="<environment_id>"
   orchestune dispatch --apply --dispatch-target codex-cloud
   # or: --codex-cloud-env "<environment_id>"
   ```

Orchestune pushes the branch, runs `codex cloud exec --env <environment_id> --branch <branch>` non-interactively, and tracks Cloud task status alongside PR/Outcome records (warns and falls back to no-op if the ID is missing).

---

## 5. Setting Up Local `claude` / `agy` / `codex` / `grok` CLI Dispatch

> [!NOTE]
> Outside GitHub Actions, omitting `--dispatch-target` selects `auto`, preferring `claude` -> `agy` -> `codex` -> `grok` on `PATH` (falling back to no-op if none are found). Pass a preset explicitly to pin a target.

Install the prerequisite CLI (e.g., `npm install -g @anthropic-ai/claude-code`, verify `claude --version`) and use a built-in preset:

```bash
orchestune dispatch --apply --dispatch-target claude-cli   # or agy-cli / codex-cli / grok-cli / auto
```

Each preset runs non-interactively in the subtask worktree with permission-bypass flags (`claude -p ... --permission-mode bypassPermissions`, `agy -p ... --add-dir . --dangerously-skip-permissions`, `codex exec ... --dangerously-bypass-approvals-and-sandbox`, `grok -p ... --always-approve --no-plan --no-auto-update --output-format streaming-json`).

- **Reviewer selection**: When only one of `claude` or `codex` is on `PATH`, unoverridden `auto` uses that vendor. With both or neither installed, cross-vendor defaults apply (`claude-cli`/`cloud-routine` -> Codex; `codex-cli`/`codex-cloud`/`agy-cli`/`grok-cli` -> Claude). Pin globally with `reviewer-bot = "claude"|"codex"` or per target under `[reviewer_by_target]` (when `reviewer-bot = "auto"`). Custom `local-cmd` supports `{reviewer_bot}`.
- **Review backend (`review-backend`)**: `"github-app"` (`scripts/wait_for_review.py` with `@claude`/`@codex`), `"local-cli"` (`orchestune review local`), `"subagent"` (`orchestune review record-subagent`), or `"auto"` (falls back from `github-app` to `local-cli` on Exit 20/21 while preserving round count and reviewer; prohibited on Exit 2/11/12/30).

> [!IMPORTANT]
> **Trust Model and Security Risks**: Local CLI targets bypass approvals and sandboxes, so `--apply` requires `--allow-unsafe-agent-execution` (disallowed in config files; fail-closed; preview needs no flag). A `git worktree` is not an OS sandbox—use container/VM isolation for untrusted code or shared environments.

### Using `grok-cli` (Grok Build)

- **Auth**: Run `grok login` (`--device-auth` if headless) or set `XAI_API_KEY`.
- **Permissions & plan review**: Requires `--allow-unsafe-agent-execution`. User/project `.grok/config.toml` deny rules and `PreToolUse` hooks remain active; `--no-plan` prevents unattended plan-review stalls.
- **Profiles**: Configure `model` and `reasoning_effort` (`--model` / `--effort`) under `[execution_profiles.<name>.grok-cli]` (explicit `--profile X` fails if `grok-cli` is absent).
- **Logs & limits**: Writes NDJSON to `logs/<branch-slug>.log`. Missing `usage.input_tokens` / `output_tokens` evaluates `max_tokens_per_task` as `unknown`. Session-limit detection (#1270) is `claude-cli` only.

Run `orchestune doctor --fix` to initialize an empty repository if needed and ensure required GitHub labels exist.

### Bridging to an agent without a CLI (Muse bridge, experimental)

For app/chat-runtime agents without a CLI binary, use `scripts/muse_bridge.py` via `local-cmd`:

```toml
dispatch-target = "local"
local-cmd = "python3 scripts/muse_bridge.py --issue {issue_number} --branch {branch_name} --worktree {worktree_path} --context {context_json}"
task-timeout-seconds = 0
```

1. The supervisor atomically writes `request-<issue>.json` to `~/.orchestune-muse/inbox` (`--inbox-dir` / `ORCHESTUNE_MUSE_INBOX_DIR`) and updates `heartbeat-<issue>.txt` while waiting.
2. The external agent works in the worktree, opens a PR, runs `orchestune agent complete`, and then writes `done-<issue>.json` (`{"status": "done"}` or `{"status": "blocked", "reason": "..."}`).
3. The supervisor exits `0` on `done`, `1` on `blocked`, and `2` on timeout (keeping alive until completion avoids `early-death-window-seconds` requeues; set `task-timeout-seconds = 0`).

---

## 6. Scheduled Runs on GitHub Actions and Cross-Runner Serialization

Local file locks do not protect across CI runners or machines ([Integration Pipeline §3](architecture/integration.md#3-concurrency-control--design-assumptions)). Scheduled `orchestune dispatch` runs must satisfy the single-executor contract below.

### 6.1 Single-Executor Contract (Supported Scope)

The supported configuration is **one control executor at a time per target repository** (per-parent concurrency and cross-repo quota protection are out of scope).

| Resource / processing | Required operational condition | Guarantee of existing mechanisms |
| :--- | :--- | :--- |
| Candidate fetch, dependency/footprint checks, reservations, label/body updates, launch, recovery, GC | Serialize control processing for the same repository | `run_state.lock` protects only the same local path, not another clone or machine |
| Not-needed review, Integrator, Semantic Review, parent branch updates, Issue completion | Keep serialization from dispatch start through post-processing | Local locks and ref-conflict checks are local defenses only |
| run-state, intent journals, review state, worktrees, running PIDs | One owner manages them continuously and hands over state on transfer | Stopping concurrent runs cannot restore lost local state or PIDs on another host |

- Single-executor applies to the **control and integration plane (`dispatch` / `gc` / Integrator)**; execution workers support multi-machine Pull participation (`orchestune agent claim --next`) via Git ref CAS leases (`refs/orchestune/leases/issue-<N>`) and 3-layer Footprint checks.
- Run `orchestune gc --apply` in the same serialization group as dispatch; run `orchestune recover --apply` only after confirming the control executor has stopped.
- **Lock responsibility boundaries (3 layers)**:

  | Lock layer | Target / scope | When used and role |
  | :--- | :--- | :--- |
  | **Git ref remote exclusive lock** (`refs/orchestune/dispatch-locks/parent-issue-{N}`) | Across hosts and between single-run `dispatch --apply` and `--loop` | Primary lock when `origin` exists (`dispatch-remote-lock = "auto"`/`"required"`), held via Git ref CAS with TTL renewal (not acquired in dry-run). |
  | **`.dispatch-loop.lock`** (derived from `run_state_path`) | Duplicate `--loop` within the same local clone | Local fallback only when `origin` is absent or `dispatch-remote-lock = "off"` (rejects duplicate `--loop` with exit code `2`). |
  | **`run_state.lock`** | Local `run_state.json` mutations on the same host | Local mutex across `dispatch`/`claim`/`complete`/`gc`; released between `--loop` cycles so it never blocks `claim`/`complete`/`status`. |

### 6.2 Ownership Unit and Transfer

- Ownership is defined by where `run_state_path` resolves (linked worktrees resolve to the primary checkout via `claim/workspace.py:resolve_claim_workspace`). Separate clones or hosts are independent owners.
- Transfer order: (1) stop new ticks -> (2) confirm the old control process and post-processing finished -> (3) inspect/hand over running tasks, reservations, and worktrees -> (4) start the new owner. Combining Actions with local CLI or external cron is unprotected and unsupported.

### 6.3 Requirements for GitHub Actions

Use the mapping form for `concurrency` (string shorthand is prohibited):

```yaml
concurrency:
  group: orchestune-control-${{ github.repository }}
  cancel-in-progress: false
```

- Do not include parent Issue numbers, `github.workflow`, refs, run IDs, or runner names in `group`; share this exact group across `schedule`, `workflow_dispatch`, and all workflows controlling the repo.
- Run diagnostics, dispatch, and post-processing synchronously in one job/step (no backgrounding, child-workflow handoff, or `matrix`).
- Because GitHub replaces pending queued runs, process all `ORCHESTUNE_PARENT_ISSUES` (whitespace-separated positive integers) sequentially in one run (a manual `parent_issue` is not re-run if replaced).
- Set `timeout-minutes` with headroom for `number of parents * Integrator timeout`, and run recovery if exceeded.
- Use only external targets (`cloud-routine` / `codex-cloud`) on Actions; pass secrets via `env:` and never interpolate `inputs`/`vars` directly into `run:` with `${{ }}`.

**Local state lost on the runner**: Do not persist these via `actions/cache` or artifacts. Use a persistent self-hosted runner or local single-owner setup if the impact below is unacceptable.

| Local state (default path) | Impact when lost |
| :--- | :--- |
| `task_reclaim_counts` in `run_state.json` (`run_state_path`) | Reclaim counts (`count` / `pending`), early-death requeue counts (`early_death_retry_*`), AI review-timeout requeue counts (`review_timeout_retry_*`), and claude-cli session-limit requeue counts (`usage_limit_retry_*`) reset to 0 on every run, disabling `--max-task-reclaims` and requeue limits across runs. Per-target cooldowns (`usage_limit_cooldowns`) are also lost, risking premature retries (tasks already labeled `status:blocked-human-review` are not re-queued). |
| `active_worktrees` / `completed_worktrees` / `launch_history` in the same file | Rebuilt from GitHub labels, PRs, branches, and the parent Issue body. |
| `pending_lock_release_notices` in the same file | Re-sending of unsent external lock-release notices is lost. |
| `completion_journal` / `completion_reservations` / `completion_replay_receipts` / `recovery_receipts` in the same file | In-flight complete resumption journals and GC cross-check receipts are lost. Canonical Outcome Records remain in Issue comments; check abnormal terminations with `orchestune recover` and [State Recovery](architecture/state-recovery.md). |
| `run_state.status-intents.json` | In-flight status-repair intent journal is lost and re-planned on next observation. |
| `not_needed_review_state.json` | Pending not-needed review tracking is lost, stopping automatic closure via `not-needed-review:passed`/`failed` (check manually). |
| `run_state.promotion-reports.json` | Unreported status-repair promotions are lost (labels unaffected; damaged files withhold reports until repaired). |
| `events.jsonl` (`events_log_path`) | Dispatch history and confirmed promotion record (`promotion_events` `intent_id`); truncating/rotating risks duplicate promotion reports. |
| `logs/`, `report_dir`, `worktrees/` | Log/report history and local worktree/hold records are lost. |

#### 6.3.1 Example Workflow

Copy [`examples/dispatch-single-executor.yml`](../examples/dispatch-single-executor.yml) to `.github/workflows/orchestune-dispatch.yml` and update `ORCHESTUNE_VERSION`, cron, `timeout-minutes`, secret names, and target (for `codex-cloud`, also install/authenticate Codex CLI). The pre-dispatch gate runs `orchestune doctor --execution-mode actions --workflow <own path>` and aborts on errors or empty credentials.

#### 6.3.2 Remote Exclusive Lock Operations (Cloud Run Jobs / GitHub Actions)

```toml
dispatch-remote-lock = "required"   # default: "auto"
dispatch-lock-ttl-seconds = 900     # minimum: 60 (seconds)
```

Use `dispatch-remote-lock = "required"` on Cloud Run Jobs and GitHub Actions. Active runs renew the lock automatically when remaining TTL drops below `ttl_seconds / 2`; after OOM/kill, the next cycle reclaims expired locks via Git ref CAS. On `CONFLICT`, `FAILED`, `DENIED`, `CORRUPT`, or `OWNER_MISMATCH` / `ALREADY_ABSENT`, Orchestune fails closed (exit `2`) without falling back to `.dispatch-loop.lock`. `holder_id` resolves in order: `CLOUD_RUN_EXECUTION` -> `gha-<GITHUB_RUN_ID>[-<GITHUB_RUN_ATTEMPT>]` -> `<hostname>-<PID>`.

### 6.4 Migrating Existing Installations

To migrate from legacy per-parent groups (`orchestune-integrate-…-${{ inputs.parent_issue }}`):

1. Disable the old workflow (`gh workflow disable`) to stop new ticks.
2. Confirm no running or pending runs remain (wait for running ones to finish; do not cancel).
3. Delete the old workflow file from `.github/workflows/` (leftover files trigger `dispatch.repository.other_entrypoints` errors).
4. Add the new workflow and enable it only after `orchestune doctor` reports zero errors.

### 6.5 Diagnostics with `orchestune doctor`

```bash
orchestune doctor                                                               # Auto-detect mode (offline)
orchestune doctor --online                                                      # Include GitHub auth check
orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml [--json]
orchestune doctor --execution-mode local [--online]
```

Omitting `--execution-mode` selects `actions` only when `GITHUB_ACTIONS == "true"`, otherwise `local` (`actions` requires `--workflow`; `--workflow` in `local` mode exits `2`). Exit codes: `0` (no errors; warnings/`not_checked` allowed), `1` (configuration errors), `2` (invalid arguments).

| code | Meaning (summary of error / warning / not_checked) |
| :--- | :--- |
| `dispatch.config.readable` | error if loading/validating `orchestune.toml`/`pyproject.toml` fails |
| `dispatch.workflow.readable` | error on missing/unreadable workflow file, invalid YAML, or duplicate keys |
| `dispatch.actions.group` | ok on `orchestune-control-${{ github.repository }}`; error on shorthand, missing, split, or mismatched groups |
| `dispatch.actions.cancel` | ok only on explicit `cancel-in-progress: false`; error otherwise |
| `dispatch.actions.parallelism` | error on matrix, job-level concurrency, multiple control jobs, or background launches |
| `dispatch.actions.entrypoint` | ok if synchronous direct dispatch entrypoint is detected; not_checked otherwise |
| `dispatch.actions.target` | ok for `cloud-routine`/`codex-cloud`; error for local targets; not_checked if indeterminable |
| `dispatch.actions.credentials` | ok if required external-target credentials are exposed via `env:`; error if missing |
| `dispatch.readiness.discipline` | ok if `AGENTS.md`, `CLAUDE.md`, or `.agents/AGENTS.md` exists; warning otherwise |
| `dispatch.readiness.ci_definition` | ok if `.github/workflows/*.yml|yaml`, CI candidates, or explicit `ci-command` file exists; warning otherwise |
| `dispatch.readiness.ci_command` | ok if configured `ci-command` (or fallback script) is executable; warning otherwise |
| `dispatch.readiness.executor` | ok if execution target is available and configured; warning otherwise |
| `dispatch.readiness.reviewer` | ok if reviewer CLI is available; warning otherwise |
| `dispatch.readiness.ignore` | ok if `.gitignore` covers `orchestune.toml`, `.orchestune/`, and effective runtime paths; warning otherwise |
| `dispatch.readiness.auth` | Evaluated with `--online` only; ok if GitHub auth succeeds; warning otherwise |
| `dispatch.local.serialization` | Always not_checked in local mode (verify single ownership operationally) |
| `dispatch.repository.other_entrypoints` | Direct dispatch in other workflows: warning for standard group; error for missing/non-standard group (warning in local mode) |
| `dispatch.repository.other_control_entrypoints` | Detects `orchestune gc --apply`/`recover --apply`: ok for standard group; warning otherwise |
| `dispatch.external_ownership` | Other hosts, clones, or non-Actions entrypoints are always not_checked |
| `dispatch.state.continuity` | Continuity of persistent state, worktrees, and PIDs is always not_checked (see §6.3 table) |

### From a diagnostic code to a procedure

| What to check | Command and output | What to do |
| :--- | :--- | :--- |
| Config & readiness | `dispatch.config.readable`, `dispatch.readiness.*` | Follow row evidence to fix config, CI, target, and reviewer |
| GitHub auth | `dispatch.readiness.auth` (`--online`) | Verify `gh` installation, login, and expected user |
| Target repo | `git remote -v`, `gh repo view --json nameWithOwner` | Confirm `owner/repo` and write permissions |
| Actions config | `dispatch.workflow.readable`, `dispatch.actions.*`, `dispatch.repository.*` | Align `env:` (`ORCHESTUNE_ROUTINE_TOKEN`/`ORCHESTUNE_ROUTINE_ID` or `ORCHESTUNE_CODEX_CLOUD_ENV`), group, and layout with §6.3 and [workflow example](../examples/dispatch-single-executor.yml) |

Detected direct entrypoints are `orchestune dispatch`, `orchestune-dispatch`, and `python -m orchestune.dispatch.dispatcher` (`--apply` only); variable-expanded commands, `uses:`, and called scripts yield `not_checked`. This repository itself does not run scheduled Actions dispatch; see [migration and recovery](status-labels.md) for ledger-loss details.

### 6.6 Choosing Between Local Continuous Loop (`--loop`) and Scheduled GitHub Actions

| Aspect | Local Continuous Loop (`orchestune dispatch --apply -p <N> --loop`) | Scheduled GitHub Actions (§6.3) |
| :--- | :--- | :--- |
| Best suited for | Individual development, unattended batch runs with local CLIs | Team-shared continuous operation with Cloud targets (`cloud-routine` / `codex-cloud`) |
| Serialization / lock scope | `.dispatch-loop.lock` per local clone (`run_state.lock` per cycle) | `concurrency.group` (`orchestune-control-${{ github.repository }}`) |
| Concurrent use | **Prohibited** with scheduled Actions | **Prohibited** with local `--loop` |
| Handoff check (§6.2) | Disable Actions workflow and wait for active runs before starting `--loop` | Stop `--loop` with `Ctrl+C` and confirm exit before enabling Actions |

### 6.7 Consolidating Runtime State Files under `.orchestune/runtime/` and Manual Migration

New adoptions should place runtime files under `.orchestune/runtime/` (default in `orchestune.toml.example` and `orchestune config init`):

```toml
run-state-path = ".orchestune/runtime/run_state.json"
events-log-path = ".orchestune/runtime/events.jsonl"
not-needed-review-state-path = ".orchestune/runtime/not_needed_review_state.json"
log-dir = ".orchestune/runtime/logs"
worktree-root = ".orchestune/runtime/worktrees"
report-dir = ".orchestune/reports/dispatch"
```

Sidecar files (`.lock`, `.status-intents.json`, `.promotion-reports.json`, `.dispatch-loop.lock`) live alongside `run-state-path`, so `.gitignore` only needs `orchestune.toml` and `.orchestune/`. `dispatch`, `maintenance`, `claim`, `complete`, `gc`, and `recover` share path resolution via `resolve_claim_workspace()` (pass `--run-state-path` to `orchestune status` when using this layout).

#### Manual Migration from Root-Level Layout

Root-level runtime layouts remain supported without implicit migration. To migrate manually:

1. **Stop & drain**: Stop `dispatch --loop` or Actions and clear `active_worktrees` via `orchestune gc --apply`.
2. **Move files**: Create `.orchestune/runtime/` and move `run_state.json` (plus sidecars), `events.jsonl`, `not_needed_review_state.json`, `logs/`, and `worktrees/` into it (run `git worktree repair .orchestune/runtime/worktrees/<name>` from the primary checkout if moving linked worktrees).
3. **Update config**: Add the 6 paths to `orchestune.toml` (or `[tool.orchestune]`) and ensure `orchestune.toml` and `.orchestune/` are in `.gitignore`.
4. **Verify**: Run `orchestune doctor --execution-mode local` and confirm `dispatch.config.readable` and `dispatch.readiness.ignore` are `ok`.

---

## Local Execution Setup

Try Orchestune in a disposable directory without GitHub auth, `gh`, remotes, or labels (command details in [Local Execution & Launch Context §1](usage/local-and-context.md#1-local-autonomous-execution-orchestune-local)).

### Prerequisites

- Orchestune, Git, and a supported Python running as `python`
- Authenticated online `codex` or `claude` CLI on `PATH` (`--version` succeeds; offline model calls unsupported)
- Clean branch checkout (`git status --porcelain` and `git remote -v` empty) with passing initial CI

### Create the sample

Commit `calc.py`, `test_calc.py`, `AGENTS.md`, and `.gitignore` (`__pycache__/`, `*.pyc`, `/.serena/`), and place the request outside the repo (`../local-request.txt`). `orchestune local` adds `/.orchestune/` to Git `info/exclude` automatically.

POSIX shell:

```bash
mkdir trial-sample
cd trial-sample
git init -b main
git config user.name "Trial User"
git config user.email "trial@example.com"
cat > calc.py <<'EOF'
def add(a, b):
    return a + b
EOF
cat > test_calc.py <<'EOF'
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)


if __name__ == "__main__":
    unittest.main()
EOF
cat > AGENTS.md <<'EOF'
# Agents

Verification command: `python -m unittest test_calc.py`
EOF
cat > .gitignore <<'EOF'
__pycache__/
*.pyc
/.serena/
EOF
git add calc.py test_calc.py AGENTS.md .gitignore
git commit -m "Add the trial sample"
test -z "$(git status --porcelain)"
test -z "$(git remote -v)"
python -m unittest test_calc.py
printf '%s\n' 'calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。' > ../local-request.txt
```

PowerShell:

```powershell
New-Item -ItemType Directory -Name trial-sample | Out-Null
Set-Location trial-sample
git init -b main
git config user.name "Trial User"
git config user.email "trial@example.com"
function Write-Sample([string]$Name, [string]$Body) {
    [System.IO.File]::WriteAllText((Join-Path (Get-Location) $Name), $Body)
}
Write-Sample calc.py @"
def add(a, b):
    return a + b

"@
Write-Sample test_calc.py @"
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)


if __name__ == "__main__":
    unittest.main()

"@
Write-Sample AGENTS.md @"
# Agents

Verification command: ``python -m unittest test_calc.py``

"@
Write-Sample .gitignore @"
__pycache__/
*.pyc
/.serena/

"@
git add calc.py test_calc.py AGENTS.md .gitignore
git commit -m "Add the trial sample"
if (git status --porcelain) { throw "checkout is not clean" }
if (git remote -v) { throw "a remote is configured" }
python -m unittest test_calc.py
[System.IO.File]::WriteAllText((Join-Path (Split-Path (Get-Location) -Parent) "local-request.txt"), "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。`n")
```

### Approve the plan

```bash
# Codex CLI example (use --agent claude for Claude Code, or --request-file ../local-request.txt)
orchestune local start --repo . --request "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。" --agent codex --ci-command "python -m unittest test_calc.py"
```

On a TTY, verify `trial_id`, `goal`, `write_paths`, `ci_argv`, and `plan_digest`, then type `y`. Without a TTY, redirect stdout outside the repo (`> ../local-start.txt`), verify `effective_phase: planned` and `reason: approval_required`, and resume:

```bash
orchestune local resume "$job_id" --repo . --approve-plan "$digest"
```

### Read the result and decide

```bash
orchestune local status "$job_id" --repo . --verbose
orchestune local result "$job_id" --repo .
```

Use `effective_phase: ready (ローカルの採用候補)`, `approved_plan_digest`, passing CI and separate-session review on the same `head_sha`, and `diff:` (or `git diff "$base_sha" "$head_sha"`) — not exit codes — to decide:

```bash
# Keep result without merging
orchestune local result "$job_id" --repo . --decision keep

# Fast-forward into the clean starting branch and record adoption
git merge --ff-only "orchestune/local/$job_id"
orchestune local result "$job_id" --repo . --decision adopted
```

After you record a decision with `--decision`, the closed job still appears in `orchestune local status` and remains selectable in `orchestune local result` on an interactive TTY.
