---
name: "local-ci-developer"
description: "Router skill for planning, issue filing, TDD, local CI, PRs, review, and outcome reporting."
---

# Local CI & TDD Developer Skill

Routes the workflow: [stages.toml](../../orchestune/workflow/stages.toml) owns metadata ([schema](../../docs/plans/local-ci-workflow-enforcement.md#stage-definitions-file)); `references/` own procedures. Stage data is guidance, never approval.

> [!NOTE]
> Instructions are English; reply to the user in their preferred language.

> [!IMPORTANT]
> **No Direct Label Ops**: Never run `--add-label`/`--remove-label` or mutate labels directly. `orchestune agent claim` manages labels; report outcomes only via `orchestune agent complete` (Issue comments, never PR comments).

## Execution Modes & Preflight (Step 0)

| Item | Interactive | Non-Interactive (Auto / Existing Issue) |
| :--- | :--- | :--- |
| **Plan Approval (Step 1)** | Present plan & wait | Bypass after writing `<session-dir>/implementation-plan.md` |
| **Issue Creation (Step 2)** | File via backend if needed | Use prompt issue number |
| **Escalation** | Ask user | `orchestune agent complete --apply --issue <N> --result blocked --reason <REASON>` |

- **Preflight**: Check `uv --version`, `uv lock --check`, `gitleaks version`, `gh auth status` (or MCP). Lock backend in `<planning-session-dir>/implementation-plan.md`.
- **Reviewer**: Before claim, run `orchestune review resolve-bot --target <target> [--override <claude|codex|skip>]` (`claude-cli`, `codex-cli`, `agy-cli`, `grok-cli`; config: `orchestune.toml`/`pyproject.toml` `reviewer-bot`, `reviewer_by_target`). Never pass `auto`/guess; unresolved uses `--bot-name skip` without prompting. Reuse across rounds (`--switch-reviewer` needs user instruction).
- **Session Dir**: Create `<planning-session-dir>` via `./scripts/create-session-dir.sh planning <task>` (`create-session-dir.ps1` on Windows) under `.orchestune/tmp/<name>-<UTC timestamp>-<random>/`. After claim, create `<session-dir>` (`task <issue>`), migrate `implementation-plan.md`, keep artifacts there. Keep claim/worktree during waits; never publish `blocked` while waiting.
- **Fast-Path & Context**: Docs/typos skip **Steps 3–8**; **Step 9 CI** stays mandatory (`ci-evidence-source = "remote"` waits for PR checks). Context export: `orchestune agent context export --issue <issue_number>` (separate from `context.json`; does not replace `orchestune agent claim <issue_number> --apply` or stale-read checks).

## Initial Footprint (Before Issue Creation or Claim)

Inspect code/tests before Issue creation or claim ([issue-design-review](../issue-design-review/SKILL.md)). Record plan/preflight/backend/reviewer/files in Step 1; declare/verify Footprint YAML in Step 2 ([worktree.md](references/worktree.md#initial-footprint-procedure)).

## Development Steps

During #822, follow [code-analysis-observation-822.md](../../docs/plans/code-analysis-observation-822.md). Check `orchestune agent workflow --help` and run `orchestune agent workflow next --issue <N> --session-dir <session-dir> --json` / `workflow check`; else follow:

| Step | Item | Stage | Procedure |
| :--- | :--- | :--- | :--- |
| **0–2** | **Prepare / Issue** | `prepare` | Above |
| **2.5** | **Worktree** | `claim` | [worktree.md](references/worktree.md) |
| **2.6** | **Impact Scope** | `scope` | [impact-scope.md](references/impact-scope.md) |
| **3–9** | **TDD & Local CI** | `implement` | [tdd.md](references/tdd.md) ([local-ci.sh](../../scripts/local-ci.sh) / [local-ci.ps1](../../scripts/local-ci.ps1)) |
| **10** | **PR Creation** | `pr` | [pr.md](references/pr.md) |
| **11** | **Automated LLM PR Review** | `review` | [review-loop.md](references/review-loop.md) (`review-reply` as PR comment) |
| **12** | **Outcome Declaration** | `complete` | `--reviewer` & `--review-reply` |

### Completion commands

With stale-read gate enabled, pass `--read-evidence <session-dir>/read-evidence.json` for `done` (rerun CI/review if HEAD advances):

```bash
orchestune agent complete --apply --issue <N> --result not-needed
orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <claude|codex|skip> --review-reply <session-dir>/review-reply.md
orchestune agent complete --apply --issue <N> --result blocked --reason <REASON>
```

`done`/`blocked` require a claim; `complete` keeps the worktree ([worktree.md](references/worktree.md)).
