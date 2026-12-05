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
| Check next workflow action | `orchestune workflow next --issue <N> --session-dir <dir> --json` | Read-only guidance for current stage and next step | [usage.md — workflow next](usage/claim-and-complete.md#3-next-workflow-action-orchestune-workflow-next) |
| Audit pre-completion gates | `orchestune workflow check pre-complete --issue <N> --session-dir <dir>` | Read-only verification of PR, CI, review, and read evidence | [usage.md — workflow check](usage/claim-and-complete.md#4-read-only-workflow-gates-orchestune-workflow-check) |
| Pull next eligible child task | `orchestune claim --next -p <EPIC> --apply --json` | Claim 1 eligible task after dependency, footprint, and lease checks (pairs with `orchestune-worker`) | [usage.md — Pull Workers](usage/claim-and-complete.md#participating-pull-workers-orchestune-claim---next-and-orchestune-worker) |
| Run integration & GC only | `orchestune-dispatch --apply --integrate-only -p <EPIC>` | Auto-integrate completed Pull-worker PRs, close children, run GC | [usage.md — Pull Workers](usage/claim-and-complete.md#participating-pull-workers-orchestune-claim---next-and-orchestune-worker) |
| Collect handed-off worktrees | `orchestune gc --apply` | Reclaim `handoff-ready` worktrees and temporary resources | [usage.md — gc](usage/claim-and-complete.md#5-garbage-collecting-handoff-ready-tasks-orchestune-gc) |
| Compact runtime ledgers | `orchestune maintenance compact --apply` | Safely archive and compact `events.jsonl` and `run_state.json` | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-runtime-ledger-compaction-and-artifact-pruning-orchestune-maintenance) |
| Prune old reports & scratch | `orchestune maintenance prune --apply` | Remove old dispatch reports, `.orchestune/tmp/`, and logs | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-runtime-ledger-compaction-and-artifact-pruning-orchestune-maintenance) |

> **Important**: Never mutate GitHub `status:*` labels directly (for example via `gh issue edit --add-label`). All label transitions must go through `orchestune claim`, `complete`, `recover`, the Dispatcher, or the Integrator.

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
| `child-review-gate` (`legacy` / `skipped` / `not_pass` / `sha_mismatch` / `absent`) | A child PR lacked passing review evidence matching the commit SHA being merged, so the parent branch update stopped fail-closed | **Before handoff (`absent` or rejected `complete`)**: finish review for the latest HEAD and run `orchestune complete --apply`. **Already handed off (`legacy` / `skipped` / `not_pass` / `sha_mismatch`)**: rerunning `complete` for the same claim only replays the saved result (changed review args fail with `request_fingerprint_mismatch`), so only for runs you explicitly accept, resume with `--child-review-gate off` and clear `status:blocked-human-review` on the parent issue (details: [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate)) |
| `final_pr_conflict` | Pre-PR merge-tree check detected a conflict between `origin/main` and `parent/issue-<N>` | Merge `origin/main` into `parent/issue-<N>`, resolve conflicts, and push; the next cycle resumes automatically |
| `manual-merge-required` | Rebase or integration hit a merge conflict or CI failure on a child branch | Rebase and fix the branch manually until CI passes, then resume via `recover` if needed |
| Restarting a completed `blocked` task | Blocker is resolved and you want to restart the task under a new claim generation | From the primary checkout, run `orchestune recover --issue <N> --claim-id <old> --reason "blocker resolved" --restart-blocked` (preview first, then add `--apply`) |

---

### 2.2 Releasing an orphaned `status:in-progress` issue

When an interrupted session or another machine leaves an issue stuck in `status:in-progress` with no local claim, worktree, remote branch, or open PR, release it safely with `--release-abandoned-in-progress`:

```bash
# 1. Preview first to verify all orphan safety checks pass
orchestune recover --issue <N> --release-abandoned-in-progress

# 2. Apply (returns the issue to status:queued by default)
orchestune recover --issue <N> --release-abandoned-in-progress --apply

# Or route it to human review instead
orchestune recover --issue <N> --release-abandoned-in-progress --target-status blocked-human-review --apply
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
- If bounded resumes still do not complete, never treat a timeout as pass or skip; stop safely with `orchestune complete --apply --issue <N> --result blocked --reason review-timeout` (or `review-stalled`).
- Switching reviewers requires explicit human approval via `--switch-reviewer`. See [usage.md — Resuming and replacing review triggers](usage/claim-and-complete.md#resuming-and-replacing-review-triggers) and [usage.md — Review wait timeouts and stalls](usage/claim-and-complete.md#review-wait-timeouts-and-stalls).

---

### 2.4 Local CI is slow or `complete` failed under `local-fast-and-remote`

On 2-CPU environments (such as Antigravity VMs), separate fast local feedback from the remote full gate:

- **During TDD / implementation iterations**: Run only the targeted tests with `--no-cov` (`uv run pytest <target> --no-cov`).
- **Right before commit / PR creation**: When remote CI gating is enabled (`ci-evidence-source = "local-fast-and-remote"` or `"remote"`), run `./scripts/local-ci.sh --mode fast` (Windows: `.\scripts\local-ci.ps1 -Mode fast`) once before pushing, then let GitHub Actions complete the full gate.
- **If `complete` rejects `fast` evidence**:
  - Under `ci-evidence-source = "local"` (default) or `"local-or-remote"`, local `fast` evidence alone is **rejected fail-closed**.
  - Under `local-fast-and-remote`, offline runs, missing `required-ci-checks`, or unpassed remote checks also cannot complete on `fast` alone.
  - Either wait for all remote Required Checks to pass, or run `./scripts/local-ci.sh --mode full` locally to record `full` evidence before retrying `orchestune complete --apply`.

For recommended 2-CPU VM environment variables (`ORCHESTUNE_TEST_WORKERS=2`, `ORCHESTUNE_SHARED_MYPY_CACHE=1`, etc.) and auto-promotion rules to `full`, see [usage.md — Local CI Modes](usage/claim-and-complete.md#local-ci-modes-fast--full-and-2-cpu-vm-profile).

---

### 2.5 Worktree or Footprint conflict / expansion needed

- **Need to edit a file outside the declared Footprint**: Widen the held reservation and remote lease from inside the task worktree before committing (editing the Issue body manually does not expand an active reservation):
  ```bash
  orchestune claim <issue_number> --apply --amend-footprint --add-path <path>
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

## 4. Reference Links

- **Setup, Cloud Targets & GitHub Actions Single-Executor Contract**: [setup.md](setup.md)
- **Full CLI Reference, Plan Schema & Integration Gates**: [usage.md](usage.md)
- **Status Labels & Transition Rules**: [status-labels.md](status-labels.md)
- **Verification Contracts & Fault-Detection Matrix**: [verification-contracts.md](verification-contracts.md)
