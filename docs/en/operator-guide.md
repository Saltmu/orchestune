# Operator Guide (Daily Operations & Troubleshooting)

> **Documentation Layers (3-Tier Structure)**
> - **Quickstart (5-minute start)**: [quickstart.md](quickstart.md)
> - **Operator Guide (this document)**: Daily command cheat sheet and reverse-lookup troubleshooting
> - **Reference (canonical specifications & contracts)**: [setup.md](setup.md) / [usage.md](usage.md) / [status-labels.md](status-labels.md) / [verification-contracts.md](verification-contracts.md)

This guide is a task-oriented reference for day-to-day Orchestune operators: the commands you run most often, reverse-lookup recovery steps when something stops, and how to choose between `replan`, `remediate`, `recover`, and `maintenance`. For exhaustive CLI flags and internal ledger schemas, see the canonical references in [usage.md](usage.md) and [setup.md](setup.md).

---

## 1. Daily Command Cheat Sheet

Commands that mutate GitHub or local state default to **preview (read-only)** mode and execute only when `--apply` is passed.

| Goal | Command (minimal form) | Purpose / Notes | Reference |
| :--- | :--- | :--- | :--- |
| Inspect parent & child progress | `orchestune status -p <EPIC>` | Parent dashboard, last integration observation, stuck tasks | [usage.md — status](usage/dispatch-and-integration.md#4-dispatch-status-orchestune-status) |
| Triage human-review blocks | `orchestune status --detail` | Summarize reason markers and next commands on `status:blocked-human-review` | [usage.md — status --detail](usage/dispatch-and-integration.md#5-blocked-human-review-triage-orchestune-status---detail) |
| Check next workflow action | `orchestune agent workflow next --issue <N> --session-dir <dir> --json` | Read-only guidance for current stage and next step | [usage.md — workflow next](usage/claim-and-complete.md#3-next-workflow-action-orchestune-agent-workflow-next) |
| Audit pre-completion gates | `orchestune agent workflow check pre-complete --issue <N> --session-dir <dir>` | Read-only verification of PR, CI, review, and read evidence | [usage.md — workflow check](usage/claim-and-complete.md#4-read-only-workflow-gates-orchestune-agent-workflow-check) |
| Pull next eligible child task | `orchestune agent claim --next -p <EPIC> --apply --json` | Claim 1 eligible task after dependency, footprint, and lease checks (pairs with `orchestune-worker`) | [usage.md — Pull Workers](usage/claim-and-complete.md#participating-pull-workers-orchestune-agent-claim---next-and-orchestune-worker) |
| Auto-patrol across all open EPICs | `orchestune agent claim --next --any-parent --apply --ttl 3600 --json` | Auto-discover open EPICs and claim 1 task with short TTL (dry-run exits `23` when empty) | [usage.md — Pull Workers](usage/claim-and-complete.md#participating-pull-workers-orchestune-agent-claim---next-and-orchestune-worker) |
| Run integration & GC only | `orchestune-dispatch --apply --integrate-only -p <EPIC>` | Auto-integrate completed Pull-worker PRs, close children, run GC | [usage.md — Pull Workers](usage/claim-and-complete.md#participating-pull-workers-orchestune-agent-claim---next-and-orchestune-worker) |
| Collect handed-off worktrees | `orchestune gc --apply` | Reclaim `handoff-ready` worktrees and temporary resources | [usage.md — gc](usage/claim-and-complete.md#5-garbage-collecting-handoff-ready-tasks-orchestune-gc) |
| Compact runtime ledgers | `orchestune maintenance compact --apply` | Safely archive and compact `events.jsonl` and `run_state.json` | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-runtime-ledger-compaction-and-artifact-pruning-orchestune-maintenance) |
| Prune old reports & scratch | `orchestune maintenance prune --apply` | Remove old dispatch reports, `.orchestune/tmp/`, and logs | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-runtime-ledger-compaction-and-artifact-pruning-orchestune-maintenance) |

> **Important**: Never mutate GitHub `status:*` labels directly (for example via `gh issue edit --add-label`). All label transitions must go through `orchestune agent claim`, `complete`, `recover`, the Dispatcher, or the Integrator.

---

## 2. Reverse-Lookup Troubleshooting

### 2.1 `status:blocked-human-review` appeared

Start by collecting the reason markers to see which gate stopped execution:

```bash
orchestune status --detail
```

Common causes and first-response actions (see [status-labels.md](status-labels.md) for the canonical state transition rules):

| Reason marker / cause | What happened | First-response action |
| :--- | :--- | :--- |
| `child-review-gate` (`legacy` / `skipped` / `not_pass` / `sha_mismatch` / `absent`) | A child PR lacked passing review evidence matching the commit SHA being merged, so the parent branch update stopped fail-closed | **Before handoff (`absent` or rejected `complete`)**: finish review for the latest HEAD and run `orchestune agent complete --apply`. **Already handed off (`legacy` / `skipped` / `not_pass` / `sha_mismatch`)**: rerunning `complete` for the same claim only replays the saved result (changed review args fail with `request_fingerprint_mismatch`), so only for runs you explicitly accept, resume with `--child-review-gate off` and clear `status:blocked-human-review` on the parent issue (details: [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate)) |
| `final_pr_conflict` | Pre-PR merge-tree check detected a conflict between `origin/main` and `parent/issue-<N>` | Merge `origin/main` into `parent/issue-<N>`, resolve conflicts, and push; the next cycle resumes automatically |
| `manual-merge-required` | Rebase or integration hit a merge conflict or CI failure on a child branch | Rebase and fix the branch manually until CI passes, then resume via `recover` if needed |
| Restarting a completed `blocked` task | Blocker is resolved and you want to restart the task under a new claim generation | From the primary checkout, run `orchestune recover --issue <N>` (preview first, then add `--apply`) |

---

### 2.2 Releasing an orphaned `status:in-progress` issue

When an interrupted session or another machine leaves an issue stuck in `status:in-progress` with no local claim, worktree, remote branch, or open PR, preview and release it safely with `orchestune recover`:

```bash
# 1. Preview first to verify all orphan safety checks pass
orchestune recover --issue <N>

# 2. Apply (returns the issue to status:queued by default)
orchestune recover --issue <N> --apply

# Or route it to human review instead
orchestune recover --issue <N> --to blocked-human-review --apply
```

- If a local active worktree, valid remote lease, remote branch, or open PR still exists, the command **rejects fail-closed**.
- For ordinary stopped local claims, marker repair, or operator-confirmed external stops, see [usage.md — recover](usage/recovery-and-maintenance.md#1-local-claim-recovery-orchestune-recover).

---

### 2.3 Review wait hit timeout or stall

`scripts/wait_for_review.py` always finishes in bounded time and writes diagnostics to `--output-file`:

| Exit code | Meaning | Recovery action |
| :--- | :--- | :--- |
| **Exit `20`** | Exceeded `--timeout` (default 1800s; `review_timeout`) | Confirm the original process has exited, then resume **once** with `--no-post --round <n>` for the same reviewer |
| **Exit `21`** | Active tracker unchanged for `--stall-grace` (default 600s; `review_stalled`) | Inspect the last tracker update (and workflow run if visible), then resume with `--no-post --round <n>` |
| **Exit `30`** | No target-round result, partial/stale snapshot, or Completed without body | Do not judge as pass; re-fetch with `--no-post` (a tracker table alone is never review evidence) |

- **Single wait process only**: Never run a background waiter alongside a foreground polling loop, and never use `pgrep -f` / `pkill -f`.
- If bounded resumes still do not complete, never treat a timeout as pass or skip; stop safely with `orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout` (or `review-stalled`).
- Switching reviewers requires explicit human approval via `--switch-reviewer`. See [usage.md — Resuming and replacing review triggers](usage/claim-and-complete.md#resuming-and-replacing-review-triggers) and [usage.md — Review wait timeouts and stalls](usage/claim-and-complete.md#review-wait-timeouts-and-stalls).

---

### 2.4 Local CI is slow or `complete` failed under `local-fast-and-remote`

On 2-CPU environments (such as Antigravity VMs), separate fast local feedback from the remote full gate:

- **During TDD / implementation iterations**: Run only the targeted tests with `--no-cov` (`uv run pytest <target> --no-cov`).
- **Right before commit / PR creation**: When remote CI gating is enabled (`ci-evidence-source = "local-fast-and-remote"` or `"remote"`), run `./scripts/local-ci.sh --mode fast` (Windows: `.\scripts\local-ci.ps1 -Mode fast`) once before pushing, then let GitHub Actions complete the full gate.
- **If `complete` rejects `fast` evidence**:
  - Under `ci-evidence-source = "local"` (default) or `"local-or-remote"`, local `fast` evidence alone is **rejected fail-closed**.
  - Under `local-fast-and-remote`, offline runs, missing `required-ci-checks`, or unpassed remote checks also cannot complete on `fast` alone.
  - Either wait for all remote Required Checks to pass, or run `./scripts/local-ci.sh --mode full` locally to record `full` evidence before retrying `orchestune agent complete --apply`.

For recommended 2-CPU VM environment variables (`ORCHESTUNE_TEST_WORKERS=2`, `ORCHESTUNE_SHARED_MYPY_CACHE=1`, etc.) and auto-promotion rules to `full`, see [usage.md — Local CI Modes](usage/claim-and-complete.md#local-ci-modes-fast--full-and-2-cpu-vm-profile).

---

### 2.5 Worktree or Footprint conflict / expansion needed

- **Need to edit a file outside the declared Footprint**: Widen the held reservation and remote lease from inside the task worktree before committing (editing the Issue body manually does not expand an active reservation):
  ```bash
  orchestune agent claim <issue_number> --apply --amend-footprint --add-path <path>
  ```
- **Footprint overlap warning with another task**: Interactive claims may proceed while recording the overlap and rebasing if the other task merges first (details: [usage.md — Footprint overlap warnings](usage/claim-and-complete.md#footprint-overlap-warnings) and [Widening the reservation](usage/claim-and-complete.md#widening-the-reservation---amend-footprint)).
- **Interrupted claim or unrecovered reservation**: Follow the printed diagnostic action (`--resume <claim_id>` or `orchestune recover`; see [usage.md — recover](usage/recovery-and-maintenance.md#1-local-claim-recovery-orchestune-recover)).

---

## 3. Choosing Between `replan`, `remediate`, `recover`, and `maintenance`

Pick the command by **what you need to change**. All four default to read-only preview mode.

| Command | Scope | When to use | Do not use for | Reference |
| :--- | :--- | :--- | :--- | :--- |
| **`orchestune replan`** | Unstarted decomposition generation | Requirements changed and you want to replace **unstarted** child tasks with a new generation safely | Erasing in-progress or completed work (stops to preserve history) | [planning-and-provision.md §4 replan](usage/planning-and-provision.md#4-replacing-an-unstarted-decomposition-generation-orchestune-replan) |
| **`orchestune remediate`** | Additional task inside a parent EPIC | Add a **repair subtask** (missing test, bug fix) into an active or integrating parent scope | Rebuilding an entire decomposition generation (use `replan`) | [usage.md — remediate](usage/planning-and-provision.md#5-add-parent-scope-repair-tasks-with-remediate) |
| **`orchestune recover`** | Single issue claim / state | Release a stopped local claim, restore a claim marker, restart a `blocked` task, or release an orphaned `in-progress` issue | Force-killing live processes without confirming stop | [usage.md — recover](usage/recovery-and-maintenance.md#1-local-claim-recovery-orchestune-recover) |
| **`orchestune maintenance`** | Ledger files & old artifacts | Compact `events.jsonl` / `run_state.json` (`compact`) or prune old dispatch reports and `.orchestune/tmp/` (`prune`) | Routine collection of completed worktrees (use `orchestune gc` first) | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-runtime-ledger-compaction-and-artifact-pruning-orchestune-maintenance) |

---

## 4. Automated Patrol Participation for Scheduled Web AI Tasks (3-Step Onboarding)

Treat open GitHub EPIC issues as a task board so VM-backed Web AI agents (scheduled tasks, cloud sessions) can autonomously claim, implement, open PRs, and report completion without setting up a webhook server or public API.

### Step 1: Install Skills in the Target Repository

From the repository root, install the Orchestune skills (including `orchestune-worker`) into the project:

```bash
orchestune skills install --target all --scope project
```

### Step 2: Configure Minimum-Privilege GitHub Authentication (Fine-grained PAT)

Provide a repository-scoped **Fine-grained PAT** (or `gh auth login`) to the Web AI VM with the following minimum repository permissions:

| Repository permission | Access level | Purpose |
| :--- | :--- | :--- |
| **Contents** | Read and write | Push task branches; acquire and release remote CAS leases (`refs/orchestune/leases/*`) |
| **Issues** | Read and write | Inspect EPIC/child issues, post Outcome Records, and transition status labels |
| **Pull requests** | Read and write | Create/update PRs and post review reply comments |
| **Actions** | Read-only | Inspect remote CI workflow run status |
| **Checks** | Read-only | Verify PR Required Checks (remote CI evidence) |

Verify authentication at the start of every run with `gh auth status`. **If unauthenticated or permissions are missing, stop safely without mutating state or retrying.**

### Step 3: Register the Scheduled Web AI Task

On ephemeral VMs (where local `run_state.json` and worktrees do not persist across runs), keep each scheduled run self-contained: **lightweight dry-run pre-check → short-TTL claim → implement/PR/review → `complete --apply`**.

```bash
# 1. Partial clone on a fresh VM (or refresh refs on an existing checkout)
git clone --filter=blob:none <repo_url> && cd <repo_dir>
# (Existing checkout: git fetch --prune)

# 2. Verify GitHub authentication (stop fail-closed if unauthenticated)
gh auth status

# 3. Lightweight dry-run pre-check (exit immediately on Exit 23 without creating a worktree)
orchestune agent claim --next --any-parent --json

# 4. Only when eligible, claim with a short TTL (3600s) and complete 1 task via orchestune-worker
orchestune agent claim --next --any-parent --apply --ttl 3600 --json
```

> **Example scheduled prompt**: "Follow `skills/orchestune-worker/SKILL.md` with `parent_issue_number` omitted (`max_tasks: 1`). Run the `--any-parent` dry-run pre-check first; exit immediately on Exit `23`. If a task is eligible, claim it with `--apply --ttl 3600`, complete implementation, PR, review, and `orchestune agent complete --apply`."

### Role Split with the Control Plane (`--integrate-only`)

To preserve the single control-owner contract, separate Pull-worker execution from control/integration ownership:

| Role | Operator | Responsibilities | Forbidden Actions |
| :--- | :--- | :--- | :--- |
| **Execution Worker (Pull side)** | Scheduled Web AI tasks (1 or more) | `--any-parent` patrol, short-TTL (`--ttl 3600`) claim, implementation, tests, PR, review, and `orchestune agent complete --apply` (remote CI evidence + lease release) | Running `orchestune-dispatch`, mutating labels directly via `gh issue edit`, force-deleting remote leases |
| **Single Control / Integration Owner (Push side)** | Control host (exactly 1) | Run `orchestune-dispatch --apply --integrate-only -p <EPIC>` (with `--loop` if desired) for parent branch integration, child closing, GC, and **Fail-Closed expired remote lease recovery** (requeues `status:in-progress` to `status:queued` when no open PR exists, or transitions to `status:blocked-human-review` with `--adopt-pr` guidance when an unmerged open PR exists) | Running `orchestune-dispatch` concurrently from multiple hosts |

For full CLI flags and deterministic cross-EPIC ranking rules, see [usage.md — Participating Pull Workers](usage/claim-and-complete.md#participating-pull-workers-orchestune-agent-claim---next-and-orchestune-worker).

---

## 5. Reference Links

- **Setup, Cloud Targets & GitHub Actions Single-Executor Contract**: [setup.md](setup.md)
- **Full CLI Reference, Plan Schema & Integration Gates**: [usage.md](usage.md)
- **Status Labels & Transition Rules**: [status-labels.md](status-labels.md)
- **Verification Contracts & Fault-Detection Matrix**: [verification-contracts.md](verification-contracts.md)
