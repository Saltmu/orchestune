# Recovery & Runtime Maintenance

[English](recovery-and-maintenance.md) | [日本語](../../ja/usage/recovery-and-maintenance.md)

Detailed reference for `orchestune recover` and `orchestune maintenance` (`compact` / `prune` / `stats`). Back to [Usage & Command Reference](../usage.md).

---

## 1. Local claim recovery (`orchestune recover`)

Local claim resume, footprint amendment and completion no longer read or write
owner token files. They verify the caller's claim generation, Git common directory,
registered worktree and checked-out branch. Existing token files can remain;
`owner_token_digest` in old state/journals remains readable as compatibility metadata,
and no bulk state migration is needed. Routine API authentication is unchanged.

A marker identifies a worktree generation, not an OS process. Stop old agents
before reusing that worktree: a process that reads a replaced marker cannot be
distinguished from the new agent. Service callers should keep the expected claim
ID captured at launch; that old ID remains rejected after reassignment.

Run diagnosis from the primary checkout. Preview is read-only:

```bash
orchestune recover --issue <N>
orchestune recover --issue <N> --reason "worker stopped" --apply
# Repair a missing marker before resuming a pending completion:
orchestune recover --issue <N> --to restore-marker --apply
```

Diagnosis automatically identifies the active claim and generation. Apply repeats checks under the shared state lock
and worktree lock. Live workers, uncertain/external launches, changed generations,
foreign repositories and unfinished completion publication are held. Reconcile
uncertain launches with Dispatcher; restore the marker and resume publication with
its completion ID. Both interactive and dispatch claims are supported once stopped.
`--state <path>` selects the same ledger used by Dispatcher.

Release removes only that active reservation and saves a durable recovery receipt
with its generation and reason. It retains dirty work, commits, worktree, branch,
other claims, counters, intents and completion evidence. It leaves GitHub state
unchanged; use the existing engine/Outcome lifecycle for requeue, completion or
closure. Dispatcher does not resurrect the explicitly released generation.
Repeated release is idempotent. Do not delete the entire `run_state.json`.
A repeated release with the same claim ID returns `already_released` with diagnostics
from the saved receipt: `release_operation`, `release_reason`, `released_at`, `worktree`,
`worktree_action` and the current `worktree_status` (`clean`, `dirty`, `unknown` or `absent`).
Use them to tell whether the worktree still exists and who released it. Every worktree
removal by Orchestune GC also appends one line to `worktrees/worktree-removals.jsonl` before
deleting it (`removed_at`, `worktree_path`, `branch`, `claim_id`, `reason`, `pid`, `argv0`,
and `ignored_entries`, the count of items under `.orchestune/tmp/`, which are git-ignored
session files that the removal also deletes). Logging is best-effort: a failed write only
prints a warning and the removal proceeds, and the log keeps only its newest half once it
exceeds 1 MiB. A missing worktree with no matching line is therefore inconclusive; it does
not prove the removal happened outside Orchestune GC.

### Operator-confirmed external stop

First stop the execution on the provider side, verify its execution ID, terminal
state and artifacts, and keep it stopped. From the primary checkout, preview:

```bash
orchestune recover --issue <N> --confirm-external-stopped \
  --reason "execution URL and verified stop result"
# Add --apply to the same arguments after inspecting the preview.
```

A nonblank reason is required when confirming an external stop (with or without
`--apply`). The active claim's recorded claim, external, and attempt IDs are
resolved automatically from the ledger. This command sends no stop/cancel request,
kills no PID, and cannot be combined with `--to restore-marker`. It retains
worktree, branch, marker and GitHub state. `--state` follows the usual
shared-workspace path rules.

Inspect `runtime_state`, `stop_evidence_source` and
`provider_observation_reason`: fresh `running` always refuses recovery, `stopped`
uses provider evidence, and `unknown` uses the operator's confirmation. Missing
authentication, unsupported lookup or unproven provider identity is unknown;
invalid configuration refuses with `provider_config_invalid`. Apply independently
rechecks identity, PID, marker, completion and runtime under locks.

With no current completion, apply atomically records confirmation and release,
removes only the active entry, and returns `external_stop_confirmed_released`.
Pending completion, handed-off completion or a current-generation journal keeps
the entry with `external_stop_confirmed_active_retained`; resume the existing
completion (journal-only reports `completion_resume_required`) or let GC collect
a verified handoff. `completion_state_invalid` requires the usual publication
investigation; do not replace that with ledger edits, label changes or force release.
After release, use the normal requeue or completion/PR integration workflow.

Preview actions are `would_external_stop_confirm_release` and
`would_external_stop_confirm_active_retained`. Replays keep the first reason,
timestamp and snapshot, returning `already_external_stop_confirmed_released`,
`already_external_stop_confirmed_active_retained`, or
`already_external_stop_confirmed_active_absent` if another lifecycle removed the
entry. The last result does not assert that recover released it. A new execution
generation or ambiguous/corrupt evidence refuses. Success exits 0, refusal 43;
invalid external argument combinations are argument errors.

GC can use the saved operator confirmation only for unknown runtime and the same
repository and fixed execution identity. Completion progress does not invalidate
it; ownership, claim time, branch, attempt or start-time changes do. It has no TTL
and never overrides a fresh running observation. Normal Outcome, merge, ownership,
completion and WIP preservation requirements still apply.

A merged PR can be completed from its claim worktree with the usual `complete`
command when Issue, claim creation time, head, expected base, repository, merge
reachability and reopening history match. CI and publication requirements still
apply, including merges into a parent branch. Missing proof holds completion.

### Releasing a handed-off done reservation (#2381)

A done reservation that reached `handed_off` is normally finalized by GC,
but if GC cannot verify the merge (for example, the work landed via another
PR), the reservation lingers and blocks every later claim. Only when the
issue is already terminal (CLOSED or `status:done`) and the worktree is
absent may the operator release just the ledger reservation with an explicit
confirmation (no label transition is performed).

```bash
orchestune recover --issue <N> --confirm-external-stopped --apply
```

If the worktree still exists or the issue is not terminal, recovery keeps
refusing as before. The release is recorded as a release receipt.

### Operator recovery to human review (`--to blocked-human-review`) (#1643)

When an abandoned interactive claim blocks dispatch due to footprint overlap (`ClaimConflictReason.FOOTPRINT_OVERLAP`), the Dispatcher GC phase diagnoses unattended interactive claims (`InteractiveClaimInspectionRequired`) without mutating state. An operator can explicitly inspect and release the claim to human review:

```bash
# Preview
orchestune recover --issue <N> --to blocked-human-review
# Apply
orchestune recover --issue <N> --to blocked-human-review --apply
```

This verifies that the target Issue is `OPEN`, checks that `claim_id` matches the Issue footprint if present, refuses completed (`status:done`), cancelled (`status:not-needed`), or already-escalated issues, transitions the status label to `status:blocked-human-review`, cleans up the active worktree entry, and records a durable recovery receipt with reason `operator:release-to-review`. If the claim was already released previously, `--to blocked-human-review --apply` updates the status label on GitHub and reconciles the receipt without error.

### Releasing an orphaned `status:in-progress` issue (`orchestune recover`) (#2025)

When an issue is left with `status:in-progress` on GitHub even though no local claim, local worktree, remote task branch, or open PR exists, an operator can release it safely with fail-closed verification:

```bash
# Preview (default target status: queued)
orchestune recover --issue <N> --reason "orphaned in-progress issue after crashed worker"

# Apply (transition back to status:queued)
orchestune recover --issue <N> --reason "orphaned in-progress issue after crashed worker" --apply

# Transition to human review instead (supports --json)
orchestune recover --issue <N> --to blocked-human-review --reason "requires manual check" --json --apply
```

Before mutating anything, this command verifies all preconditions and stops with `held` if any check fails:
- The target issue is `OPEN` and currently holds `status:in-progress`.
- Local `run_state.json` has no active claim, pending completion reservation, or unhanded-off completion journal entry for the issue (if an active claim exists, it directs you to `--to blocked-human-review`).
- No local Git worktree exists for a task branch matching the issue.
- No open PR matches the issue or its task branch (if an open PR exists, it directs you to `orchestune agent claim <N> --adopt-pr <PR> --apply`).
- No remote task branch for the issue exists on `origin`.

When all preconditions pass with `--apply`, it transitions `status:in-progress` to `--target-status` (`queued` by default, or `blocked-human-review`) and posts an audit comment (`<!-- orchestune:abandoned-in-progress-recovery -->`) recording the verified preconditions.

---

## 2. Runtime Ledger Compaction and Artifact Pruning (`orchestune maintenance`)

Safely compacts growing `events.jsonl` and `run_state.json` ledgers and prunes old dispatch reports, `.orchestune/tmp/`, and completed `logs/` under the single-owner lock. Preview is the default (read-only); archives, updates, and deletions happen only when `--apply` is passed.

```bash
# Preview or apply ledger compaction
orchestune maintenance compact [--target all|events|run-state] [--keep-days 14] [--keep-lines 500] [--no-archive] [--json] [--apply]

# Preview or apply pruning of old reports, tmp directories, and logs
orchestune maintenance prune [--target all|reports|tmp|logs] [--keep-days 14] [--keep-latest 5] [--json] [--apply]

# Aggregate offline telemetry stats (and optionally enrich from GitHub)
orchestune maintenance stats [-p PARENT] [--days 14] [--format markdown|json] [--include-github]
```

### `orchestune maintenance compact` Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--target` | `all` | Compaction target (`all` / `events` / `run-state`). |
| `--keep-days` | `14` | Retention window in days (integer `>= 0`). For `events`, kept lines are the union with `--keep-lines`; for `run-state`, sets the retention age for completed historical records. |
| `--keep-lines` | `500` | Trailing lines of `events.jsonl` always retained (integer `>= 0`). |
| `--no-archive` | disabled | Skip writing `.gz` archives under `.orchestune/archives/` when `--apply` is used. |
| `--json` | disabled | Emit machine-readable JSON output. |
| `--apply` | disabled | Apply compaction and archiving (preview only when omitted). |

- Compacting `events.jsonl` aggregates every compacted `promotion_events` `intent_id` (deduplicated and sorted) into a leading `compaction_checkpoint` line and verifies exact equality with `confirmed_promotion_intent_ids` before atomic replacement. Any malformed JSON or invalid `promotion_events` entry fails closed without modifying the original file.

### `orchestune maintenance prune` Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--target` | `all` | Pruning target (`all` / `reports` / `tmp` / `logs`). |
| `--keep-days` | `14` | Minimum age in days for deletion eligibility (integer `>= 0`). |
| `--keep-latest` | `5` | Latest report entries always kept per parent Issue (integer `>= 1`). |
| `--json` | disabled | Emit machine-readable JSON output. |
| `--apply` | disabled | Delete eligible artifacts (preview only when omitted). |

### `orchestune maintenance stats` Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `-p`, `--parent` | none | Filter `events.jsonl`, archives, dispatch reports, and GitHub sub-issues by parent Issue number. |
| `--days` | `14` | Lookback window in days (`0` includes all history). |
| `--format` | `markdown` | Output format (`markdown` or `json`). |
| `--include-github` | disabled | Query GitHub for sub-issue `blocked-human-review` comments (`blocked_report.py`) and PR completion metrics. |

- By default `orchestune maintenance stats` runs completely offline against `events.jsonl`, `.orchestune/archives/*.jsonl.gz`, and `.orchestune/reports/dispatch/parent-*/**/result.json`, safely skipping or annotating legacy/partial records.
- Output sections: `window`, `blocked_human_review_top5`, `integrator_retry_breakdown`, `cycle_latency` (`elapsed_seconds` / `lock_hold_seconds` / `gh_calls` p50 & p95 and phase duration ranking), and `completion_metrics` (`null` with an explanatory note when data is insufficient).

### `orchestune maintenance sync`

Preview the number of new telemetry records and the planned Cloud Storage object paths with `orchestune maintenance sync`. Add `--apply` to upload. A new batch gets its final UUID on apply. A pending batch keeps its original path across retries.

Set both values in `orchestune.toml` in the repository root.

```toml
telemetry-bucket-uri = "gs://your-telemetry-bucket"
telemetry-key-path = "../secrets/telemetry-service-account.json"
```

`ORCHESTUNE_TELEMETRY_BUCKET_URI` and `ORCHESTUNE_TELEMETRY_KEY_PATH` override the corresponding TOML values. Relative key paths resolve from the primary checkout. Use a dedicated Google service account with `roles/storage.objectCreator` on the target bucket, and keep its JSON key outside Git. Apply signs a service-account JWT and uploads via the Cloud Storage JSON API. Preview does not open the key or make network requests.

Sync reads `events.jsonl`, its gzip archives, and applied `result.json` reports. Each line in the gzip payload has `schema_version: 1` and contains allowlisted metrics such as cycle timings, escalation and retry codes, completed task counts, and integration status and failure counts. Input logs, free-text reasons, Issue bodies, and credentials are excluded. Malformed input is skipped with a warning.

Objects are grouped by the UTC date of the record.

```text
gs://<bucket>/telemetry/repo=<owner>__<repo>/dt=<YYYY-MM-DD>/<YYYYMMDDTHHMMSSZ>-<source>-<uuid>.jsonl.gz
```

The repository comes from the `origin` remote. The source defaults to `ci` in CI and `local` elsewhere. Set `ORCHESTUNE_TELEMETRY_SOURCE` to `vm`, `local`, or `ci` to override it.

Sync keeps a checkpoint in `.orchestune/telemetry-sync/` per bucket and repository. It saves the pending batch before upload and uses a create-only request to replay it safely if a response is lost. Keep the checkpoint between runs, including in CI when successive jobs reuse the same inputs. Sync uses its own lock and leaves the dispatch ledgers unchanged.

Exit code `0` covers preview, a successful upload, and a no-op when configuration is incomplete or no new records exist. A partially configured destination emits a warning. Exit code `1` signals an I/O or Google API failure. Exit code `2` signals invalid configuration, an invalid service-account key or checkpoint, or another sync holding the lock.

### Protected Resources (Never Deleted or Mutated)

- **Exclusive locking**: If `.dispatch-loop.lock` or `run_state.lock` is held, maintenance refuses to run and exits with code `2`.
- **`run_state.json` protections**: `active_worktrees`, `pending_lock_release_notices`, `last_reconciled_at`, incomplete `completion_journal` / `completion_reservations` (non-`handed_off` or with pending downstream policies), `InvalidLedgerRecord` entries, and future `usage_limit_cooldowns` are always preserved.
- **`prune` protections**: Files referenced by `active_worktrees` (`launch_log_path`, `worktree_path`, `claim_id`, `issue_number`), artifacts referenced by incomplete `completion_journal` / `completion_reservations`, active `.lock` / `.report.lock` files and their directories, the latest `--keep-latest` reports per parent Issue, symlinks, and any path escaping its managed root are always skipped.

### Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Success (preview completed, `--apply` succeeded, or no-op) |
| `1` | I/O error, or fail-closed abort due to corrupt data / self-verification mismatch |
| `2` | Invalid arguments or configuration (e.g., negative `--keep-days`, `--keep-latest < 1`), or lock contention (`.dispatch-loop.lock` / `run_state.lock` held) |

### `RunState` Responsibility Classification and Rebuildability Policy

All `run_state.json` fields fall into three categories, with **GitHub (Issue state, labels, PRs) and local state (worktrees, live PIDs) always treated as the authoritative Source of Truth**:

| Category | Fields | Policy |
| :--- | :--- | :--- |
| Volatile active leases | `active_worktrees`, `usage_limit_cooldowns` | Active leases and future cooldowns are always protected; expired cooldowns are compacted. Keeps a clean boundary for future Git-ref remote leases (#1952). |
| Runtime caches | `launch_history`, `completed_worktrees`, `task_reclaim_counts`, `task_reclaim_lookup_cursor`, `last_reconciled_at` | Entries past the retention window or for closed Issues are archived and pruned; `task_reclaim_lookup_cursor` is clamped to the remaining length. |
| Crash-recovery and audit history | `pending_lock_release_notices`, `completion_journal`, `completion_reservations`, `completion_replay_receipts`, `recovery_receipts` | Incomplete records, `InvalidLedgerRecord`, and active references are always preserved. Completed (`handed_off`) historical entries past retention or for closed Issues are archived and compacted so stale reservations cannot permanently block follow-up work or GC (#1972). |

## 3. Structured Recovery Plan Preview and Approved Execution (`--plan`)

Inspect why an Issue stopped, which artifacts remain intact, and which ordered steps are safe before applying any change:

```bash
orchestune recover --issue 2442 --plan --json
orchestune recover --issue 2442 --plan --approve-plan <DIGEST> --apply
```

- Preview is strictly read-only and emits `schema_version`, `target`, `cause`, `evidence`, `resume_point`, `preserved_artifacts`, `steps` (`executable`, `waiting`, `manual`), and a canonical `digest` that excludes display timestamps and prose.
- `--plan` rejects mixing with legacy overrides (`--to`, `--confirm-external-stopped`, `--allow-repo-mismatch`, `--reason`). When a parent Issue has multiple blocked children, select a specific child Issue before applying.
- Approved execution re-observes state under lock and refuses with exit code `43` if the digest changed (for example, SHA or claim generation changed, worker restarted, API failed, or contradictory markers appeared). In v1, automatic mutation is limited to restoring a missing claim ownership marker (`restore_marker`) while preserving uncommitted changes, other reservations, and completion evidence; re-running the same approved command after restoration is a no-op.
- Post-handoff `sha_mismatch` and `final_pr_conflict` stop in `manual` mode without re-sending `complete` or bypassing review gates. Re-run `--plan --json` after resolving the stop condition to verify the updated state.
