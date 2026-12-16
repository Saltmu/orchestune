# Local Execution & Launch Context

[English](local-and-context.md) | [日本語](../../ja/usage/local-and-context.md)

Detailed reference for `orchestune local` and `orchestune agent context`. Back to [Usage & Command Reference](../usage.md). For GitHub Issue/PR integration, see [Setup Guide](../setup.md).

---

## 1. Local autonomous execution (`orchestune local`)

The `local` subcommands provide a self-contained local experience for running an autonomous coding cycle on a single task without GitHub configuration or remote repositories.

Text from `status`, `result`, `start`, and `resume` uses the same guidance block as `workflow next`. An action without the current approval digest, worktree digest, or attempt id is not shown as a command. An unconfirmed stop says to check the process and artifacts first and does not offer `--confirm-stopped` as an executable command. `--json` does not include the block.

### CLI Grammar

```text
orchestune local start [--request TEXT | --request-file FILE] [--repo PATH] [--agent claude|codex] [--ci-command TEXT] [--json]
orchestune local status [ID] [--repo PATH] [--verbose] [--json]
orchestune local resume [ID] [--repo PATH] [--approve-plan DIGEST] [--confirm-stopped ATTEMPT_ID] [--confirm-worktree DIGEST] [--request-file FILE] [--ci-command TEXT] [--json]
orchestune local result [ID] [--repo PATH] [--json]
orchestune local result [ID] --decision keep|adopted [--repo PATH] [--json]
```

- `--repo`: Target repository root path (defaults to current working directory `cwd`).
- `--request`: Request text given inline. Cannot be combined with `--request-file`. Blank, non-UTF-8, or over 1 MiB of UTF-8 text is rejected before any agent is launched.
- `--request-file`: Path to task description text file. Must be strict UTF-8, non-empty, and up to 1 MiB. Cannot be combined with `--request`. Note: Keep the request file outside the repository worktree (e.g. `../local-request.txt`) so that the working directory remains clean for `local start`.
- When both `--request` and `--request-file` are omitted: an interactive TTY prompts for the request as one line (`依頼を入力してください (1行): `); a non-interactive run fails with exit code 1 without reading standard input. EOF at the prompt exits 1; `Ctrl+C` exits 130.
- `ID`: 32-character hexadecimal string representing the local job ID (or 32-character attempt ID for `--confirm-stopped`). Obtain the full 32-character ID from `start` output, `orchestune local status --verbose`, or `orchestune local status --json` (the 8-character prefix in `status` summary output is display-only).
  - **Multi-job selection**: When `ID` is omitted on `status`, it lists all jobs, including closed jobs, in summary format (`<8char> | phase=<p> | reason=<r> | next=<cmd> | <summary>`); pass `--verbose` to print full state for each job.
  - Without an `ID`, `resume` only considers jobs that are still open. `result` also includes closed jobs. On an interactive TTY, both commands automatically select the only eligible job or prompt you to choose by number (`番号を選択してください [1-N]: `) if several are eligible. In non-interactive mode, both commands exit with code 1 if you omit the 32-character `ID`.
- `DIGEST`: 64-character hexadecimal SHA-256 string for plan digest or worktree digest. A digest from a different job ID is rejected.
- `--ci-command`: Verification command parsed without shell syntax evaluation. When specifying paths on Windows, use forward slashes and quotes (e.g. `"./scripts/local-ci.ps1"`).
- `--confirm-stopped`: Confirm a stopped background attempt ID; cannot be combined with other modification flags.
- `--approve-plan`: Cannot be combined with `--request-file` or `--ci-command`. May be combined with `--confirm-worktree` when digests match.
- `--json`: Outputs machine-readable JSON (`{"schema_version": 1, ...}`).

### Exit Code Table

| Operation / Outcome | Exit Code |
| :--- | :--- |
| `start` / `resume` reaching `ready`, or `planned` with `reason=approval_required` (or `None`) | `0` |
| `start` / `resume` with `ci_missing`, `discipline_incompatible`, `needs_attention` (verification failure, budget exhausted, etc.) | `1` |
| `TrialError` (unknown ID, ambiguous/missing job, invalid input or digest, already active, agent unavailable, corrupt state, base changed, rejected `--decision`) or `internal_error` | `1` |
| CLI argument/flag syntax error (`argparse`) | `2` |
| Interrupted execution saved as `reason=interrupted`, or `Ctrl+C` while awaiting interactive prompt | `130` |
| `status` / `result` normal inspection display (even if job is in `needs_attention`) | `0` |
| `result --decision` successful recording | `0` |

### Interactive vs Non-Interactive Flow
- **Interactive TTY** (`stdin.isatty() and stdout.isatty()`):
  If neither `--request` nor `--request-file` is given, the request is read as one line from the prompt `依頼を入力してください (1行): `. EOF at the prompt exits 1; `Ctrl+C` exits 130.
  When a plan is generated with `phase=planned` and `reason=approval_required`, the user is prompted:
  `この計画で実装しますか？ [y/N]: `
  Entering `y` (or `yes`) immediately resumes execution with the plan digest. Entering `N`, pressing Enter, or sending EOF preserves the `planned` state and exits with code 0.
- **Non-Interactive**:
  Omitting both `--request` and `--request-file` on `start` fails with exit code 1 and does not read standard input.
  After generating the plan, `start` saves the `planned` state, prints the plan and `plan_digest`, and exits with code 0 with the exact command to resume:
  ```bash
  orchestune local start --request "Add a small change" --repo .
  orchestune local resume <ID> --repo . --approve-plan <DIGEST>
  orchestune local result <ID> --repo .
  ```

### Resuming After Verification Failure, Interruption, or Dirty Worktree
When verification fails or review requests changes, the job transitions to `needs_attention` (or retries within budget) and is **not** marked as an adoptable candidate (`ready_is_current` is `false` and `effective_phase` is not `ready`).

1. **Inspect the failure or status**:
   ```bash
   orchestune local status <ID> --verbose
   ```
2. **Acknowledge Stop / Dirty Worktree (when required)**:
   - **Stopped process**: If a previous run stopped unexpectedly or the controller terminated, first acknowledge the stop receipt:
     ```bash
     orchestune local resume <ID> --confirm-stopped <ATTEMPT_ID> [--repo <PATH>]
     ```
     This records the stop confirmation, clears the pending attempt, and leaves the job safely in `needs_attention` without executing any agent or verification processes.
   - **Dirty worktree**: If uncommitted changes exist in the worktree, acknowledge and approve the working state:
     ```bash
     orchestune local resume <ID> --confirm-worktree <WORKTREE_DIGEST> [--repo <PATH>]
     ```
     This persists `approved_worktree_digest` and `approved_index_digest` without launching any processes.
3. **Resume Execution**:
   After resolving the cause (or passing `--ci-command` / `--request-file` if needed), invoke `resume` to re-run implementation, verification, and review from the checkpoint:
   ```bash
   orchestune local resume <ID> [--repo <PATH>]
   ```

### Budget Constraints
A local job is bounded by finite budgets:
- Maximum 3 implementation/fix cycles.
- Maximum 3 review rounds.
Exhausting the budget transitions the phase to `needs_attention` with `reason=budget_exhausted`.

### Meaning of `keep` vs `adopted` and Manual Adoption Flow
Changes produced by `orchestune local` live on the isolated branch `orchestune/local/<ID>` (with worktrees under `.orchestune/local/worktrees/<ID>/{impl,review}` and state under `.orchestune/local/jobs/<ID>/state.json`). Your base branch is never modified automatically.

- **`adopted`**: Records that you have manually merged `orchestune/local/<ID>` into your base branch (requires `HEAD` to include the local branch tip).
- **`keep`**: Closes the job as kept without merging into your base branch, preserving the `orchestune/local/<ID>` branch and artifacts so you can inspect or cherry-pick them later.

```bash
# 1. Verify working tree is clean and on the base branch
git -C "<source_root>" status

# 2. Fast-forward merge the local branch into your base branch
git -C "<source_root>" merge --ff-only "orchestune/local/<ID>"

# 3. Record adoption decision
orchestune local result <ID> --decision adopted --repo "<source_root>"

# Alternatively, to keep artifacts without merging into your base branch:
orchestune local result <ID> --decision keep --repo "<source_root>"
```

When you are ready to use Orchestune with GitHub Issues, PRs, and multi-task DAGs, see the [Setup Guide](../setup.md).

---

## 2. Launch context (`orchestune agent context`)

`orchestune agent context` rebuilds the local index and exports it as JSON. It has no `--apply`, `--no-apply`, or `--dry-run` flag, so it stays out of the preview and apply table at the top. An interactive session does not receive it automatically. The `context.json` file that dispatch writes in the worktree is a separate path.

### Rebuild and export

```bash
orchestune agent context rebuild --repository OWNER/REPO --issue 7
orchestune agent context export
orchestune agent context export --issue 7
```

`--db` defaults to `.orchestune/context-index.sqlite3` for both subcommands. `rebuild` requires `--repository` and one of `--parent-issue`, `--issue` (repeatable), or `--since`. A missing selector exits 2. A fetch or write failure exits 1. When the fetch fails, the command does not replace the index, so the existing file remains. Omit `--indexed-at` to use the current UTC time. `--max-pages` must be at least 1.

`export` prints the published index as JSON on stdout. When `--issue <N>` (and optional `--parent-issue`, `--tier2-limit`, `--max-bytes`, `--repository`) is given, it writes the bounded Tier 1–3 launch context for that issue using the same composition and budget rules. A missing or unreadable index exits 0 with `status` `unavailable` and an empty `artifacts` list. A corrupt file is moved to `<db>.corrupt.<nanoseconds>`.

### Tier 1 to Tier 3

The budget is UTF-8 bytes. It does not promise a tokenizer token cap.

| Tier | Contents | When it does not fit |
| :--- | :--- | :--- |
| Tier 1 | Child purpose, acceptance, footprint, and symbols; parent purpose and acceptance; confirmed outcomes of direct dependencies | Search rank does not drop it. Read it from the source of truth, not through the index |
| Tier 2 | BM25 hits from the local index, excluding the target issue, kept from the top while they fit the budget | Drop from the tail. Zero hits are allowed |
| Tier 3 | Source URLs from the kept Tier 2 hits | Bodies and diffs are not injected |

```text
context_status: ready | over_budget | unavailable
tier2_status: ready | reduced | unavailable | empty
reduction_reason: tier1_exceeds_budget | tier2_tail_dropped | null
Tier 2 missing: tier2_status=unavailable, hits=0, Tier 1 kept
defaults: tier2_limit=3 local_bytes=32768 cloud_bytes=8192
tier2: exclude target issue; min_score=1.0; min_score_ratio=0.5
acceptance: standard heading, then fallback heading, then checklist outside fences and Footprint
```

Acceptance uses a standard heading such as `受け入れ条件` first. When that is empty, it uses a fallback heading such as `期待される挙動` or `設計案・実装アプローチ`. When neither exists, it uses Markdown checklist lines outside code fences and `Footprint`. When none of those exist, acceptance stays empty and purpose is not copied.

Tier 2 drops the target issue before search. Remaining hits below an absolute score of 1.0, and below 50% of the top score, are removed. Zero remaining hits use `tier2_status` `empty`, which is separate from a missing index.

### Degradation

- `over_budget`: Tier 1 alone exceeds the budget. `reduction_reason` is `tier1_exceeds_budget`. Tier 1 stays whole and Tier 2 is empty.
- `unavailable`: Tier 1 could not be read. Tier 1 is empty and dispatch keeps the existing launch text. Do not count that launch as a successful required-input fetch.
- A missing, corrupt, or failed Tier 2 index degrades to 0 hits, as in `Tier 2 missing` above. `context_status` stays `ready` when Tier 1 fits. A readable index with no hits uses `tier2_status` `empty`, which is separate from a missing index.
- Tail trimming that stays inside the budget uses `tier2_status` `reduced`, `reduction_reason` `tier2_tail_dropped`, and `context_status` `ready`.

In an interactive session, read the JSON from `orchestune agent context export --issue <issue_number>` before implementation. Do not use it as a substitute for the `context.json` dispatch writes. Keep using `orchestune agent claim`, completed dependencies, and the stale-read gate.

---

## 3. Interactive Configuration (`orchestune config`)

Create or edit a repository's `orchestune.toml` interactively without hand-editing TOML keys:

```bash
# Create a new orchestune.toml interactively
orchestune config init

# Edit an existing orchestune.toml interactively
orchestune config edit
```

Both `init` and `edit` accept:

- `--project-dir <path>`: target repository directory (defaults to the nearest Git root, or the current directory when omitted).
- `--tui` / `--no-tui`: launch the Textual TUI (requires `orchestune[tui]`) or force the line-by-line interactive prompt.
- `--lang {ja,en}`: select the UI language in TUI mode.

---

## 4. Scratch Session Directories (`orchestune agent scratch`)

Create a unique, gitignored session directory under `.orchestune/tmp/<artifact>-<issue_or_task>-<UTC timestamp>-<random>/` for transient plans, PR bodies, review replies, and verification artifacts:

```bash
orchestune agent scratch create planning my-task
orchestune agent scratch create task 123 --project-dir /path/to/worktree
```

- `artifact`: artifact category such as `planning`, `task`, or `pr`.
- `issue_or_task`: issue number or short task slug.
- `--project-dir <path>`: target project or worktree directory (defaults to the Git root of `cwd`).
