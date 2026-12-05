# Local Trial & Launch Context

[English](trial-and-context.md) | [日本語](../../ja/usage/trial-and-context.md)

Detailed reference for `orchestune trial` and `orchestune agent context`. Back to [Usage & Command Reference](../usage.md).

---

## 1. Local autonomous trial (`orchestune trial`)

The `trial` subcommands provide a self-contained local experience for running an autonomous coding cycle on a single task without GitHub configuration or remote repositories.

Text from `status`, `result`, `start`, and `resume` uses the same guidance block as `workflow next`. An action without the current approval digest, worktree digest, or attempt id is not shown as a command. An unconfirmed stop says to check the process and artifacts first and does not offer `--confirm-stopped` as an executable command. `--json` does not include the block.

### CLI Grammar

```text
orchestune trial start [--request TEXT | --request-file FILE] [--repo PATH] [--agent claude|codex] [--ci-command TEXT]
orchestune trial status [ID] [--repo PATH] [--json]
orchestune trial resume [ID] [--repo PATH] [--approve-plan DIGEST] [--confirm-stopped ATTEMPT_ID] [--confirm-worktree DIGEST] [--request-file FILE] [--ci-command TEXT]
orchestune trial result [ID] [--repo PATH] [--json]
orchestune trial result [ID] --decision keep|adopted [--repo PATH] [--json]
```

- `--repo`: Target repository root path (defaults to current working directory `cwd`).
- `--request`: Request text given inline. Cannot be combined with `--request-file`. Blank, non-UTF-8, or over 1 MiB of UTF-8 text is rejected before any agent is launched.
- `--request-file`: Path to task description text file. Must be strict UTF-8, non-empty, and up to 1 MiB. Cannot be combined with `--request`. Note: Keep the request file outside the repository worktree (e.g. `../trial-request.txt`) so that the working directory remains clean for `trial start`.
- When both `--request` and `--request-file` are omitted: an interactive TTY prompts for the request as one line (`依頼を入力してください (1行): `); a non-interactive run fails with exit code 2 without reading standard input. EOF at the prompt exits 2; `Ctrl+C` exits 130.
- `ID`: 32-character hexadecimal string representing the unique trial ID (or attempt ID for `--confirm-stopped`). When omitted, `status`, `resume`, and `result` use the active trial for `--repo` (the store's `active_trial_id()` is read exactly once). No active trial reports `not_found`; a corrupt pointer or unsupported schema reports the store error. Recording a decision clears the active pointer, so a closed trial must be re-displayed with its explicit id.
- `DIGEST`: 64-character hexadecimal SHA-256 string for plan digest or worktree digest.
- `--ci-command`: CI verification command parsed without shell syntax evaluation. When specifying paths on Windows, use forward slashes and quotes (e.g. `"./scripts/local-ci.ps1"`).
- `--confirm-stopped`: Confirm a stopped background attempt ID; cannot be combined with other modification flags.
- `--approve-plan`: Cannot be combined with `--request-file` or `--ci-command`. May be combined with `--confirm-worktree` when digests match.

### Exit Code Table

| Operation / Outcome | Exit Code |
| :--- | :--- |
| `start` / `resume` reaching `ready`, or `planned` with `approval_required` | `0` |
| `start` / `resume` with `ci_missing`, discipline incompatible/unverified, `needs_attention`, budget exhausted, execution failure | `1` |
| Interrupted execution saved as `reason=interrupted`, or `Ctrl+C` while awaiting interactive prompt | `130` |
| Argument/input error, unknown ID, corrupt schema, precondition/lock failure, agent selection failure (`TrialError`) | `2` |
| `status` / `result` normal inspection display (even if trial is in `needs_attention`) | `0` |
| `status` / `result` unknown ID, corrupt state, or argument error | `2` |
| `result --decision` successful recording | `0` |
| `result --decision` rejected due to unconfirmed execution or head not included in base | `2` |

### Interactive vs Non-Interactive Flow
- **Interactive TTY** (`stdin.isatty() and stdout.isatty()`):
  If neither `--request` nor `--request-file` is given, the request is read as one line from the prompt `依頼を入力してください (1行): `. EOF at the prompt exits 2; `Ctrl+C` exits 130.
  When a plan is generated with `phase=planned` and `reason=approval_required`, the user is prompted:
  `この計画で開始しますか? (yes/no) [no]: `
  Entering `yes` immediately resumes execution with the plan digest. Entering `no` or sending EOF preserves the planned state and exits with code 0.
- **Non-Interactive**:
  Omitting both `--request` and `--request-file` fails with exit code 2 and does not read standard input.
  Outputs the plan and guidance, saves the planned state, and exits with code 0 with the exact command to resume:
  `orchestune trial resume <ID> --repo <PATH> --approve-plan <DIGEST>`

### Resuming After Interruption or Dirty Worktree
Acknowledgment and execution resumption are separated into two distinct steps to ensure safe state transitions without unintended side-effects:

1. **Acknowledge Stop / Dirty Worktree**:
   - **Stopped process**: If a previous run stopped unexpectedly or the controller terminated, first acknowledge the stop receipt:
     ```bash
     orchestune trial resume <TRIAL_ID> --confirm-stopped <ATTEMPT_ID> [--repo <PATH>]
     ```
     This records the stop confirmation, clears the pending attempt, and leaves the trial safely in `needs_attention` without executing any agent or CI processes.
   - **Dirty worktree**: If uncommitted changes exist in the worktree, acknowledge and approve the working state:
     ```bash
     orchestune trial resume <TRIAL_ID> --confirm-worktree <WORKTREE_DIGEST> [--repo <PATH>]
     ```
     This persists `approved_worktree_digest` and `approved_index_digest` without launching any processes.

2. **Resume Execution in a Separate Call**:
   After confirmation, invoke normal `resume` (or `resume --approve-plan <DIGEST>` if awaiting approval) to resume execution from the safe checkpoint:
   ```bash
   orchestune trial resume <TRIAL_ID> [--repo <PATH>]
   ```
   The trial safely advances through implementation, CI, and review to reach `ready`.

### Budget Constraints
A trial is bounded by finite budgets:
- Maximum 3 implementation/fix cycles.
- Maximum 3 review rounds.
Exhausting the budget transitions the phase to `needs_attention` with `reason=budget_exhausted`.

### Manual Adoption Flow
When a trial reaches `ready` and `ready_is_current` is true, the user can manually adopt the changes into their base branch:
```bash
# 1. Verify working tree is clean and on the base branch
git -C "<source_root>" status

# 2. Fast-forward merge the trial branch
git -C "<source_root>" merge --ff-only "<trial_branch>"

# 3. Record adoption decision in trial state
orchestune trial result <TRIAL_ID> --decision adopted --repo "<source_root>"

# Alternatively, to keep artifacts without adopting:
orchestune trial result <TRIAL_ID> --decision keep --repo "<source_root>"
```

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
