---
name: "workflow-template"
description: "Generic template skill orchestrating design/planning, issue filing, TDD, local CI, PR creation, automated review, and outcome reporting. Edit command placeholders for the target project's language and tools before use."
---

# Workflow Template Skill

> [!IMPORTANT]
> Generic template placed by `orchestune skills install --scope project` (or `--with-workflow-skill`). Replace `<...>` placeholders (`<PREFLIGHT_CHECK_COMMAND>`, `<INSTALL_COMMAND>`, `<TEST_COMMAND>`, `<CI_ENTRYPOINT>`, `<FORMAT_LINT_COMMAND>`, `<TYPE_CHECK_COMMAND>`) with your project's commands before use.

> [!NOTE]
> Instructions are English; write user-facing explanations, plans, questions, and replies in the user's preferred language.

> [!IMPORTANT]
> **No Direct GitHub Label Operations**: Never run `--add-label`/`--remove-label` or mutate labels directly. Orchestune manages labels; report outcomes only via `orchestune agent complete` (Issue comments, never PR comments).

## Execution Modes

| Item | Interactive Mode | Non-Interactive Mode (Auto-Dispatch / Existing Issue) |
| :--- | :--- | :--- |
| **Plan Approval (Step 1)** | Present plan & wait; before claim run `orchestune review resolve-bot --target <target> [--override <claude|codex|skip>]` (`claude-cli`, `codex-cli`, `agy-cli`, `grok-cli`; reads `orchestune.toml`/`pyproject.toml` `reviewer-bot`, `reviewer_by_target`; never pass `auto`/guess; unresolved uses `--bot-name skip` without prompting) and record it | Bypass approval after writing `<session-dir>/implementation-plan.md`; run `orchestune review resolve-bot --target <dispatch-target> [--override <claude|codex|skip>]` and record it (never guess on non-zero exit) |
| **Issue Creation (Step 2)** | Create via selected backend (`gh` CLI or GitHub MCP/Web) if needed | Use issue number from prompt (skip creation) |
| **Worktree (Step 2.5)** | Verify initial footprint, then claim and enter worktree | Verify initial footprint; reuse existing task worktree if already claimed |
| **Review Execution (Step 11)** | Reuse Step 1 reviewer without re-resolving (`--switch-reviewer` needs user instruction); unresolved uses `--bot-name skip` and stops for human review | Same: reuse Step 1 reviewer (`--switch-reviewer` needs user instruction); unresolved uses `--bot-name skip` |
| **Escalation** | Prompt user | Run `orchestune agent complete --apply --issue <N> --result blocked --reason <REASON>` |

- **Fast-Path (Typo / Docs)**: Skip **Steps 3–8 (TDD)** when logic is unchanged; **Step 9 Local CI (`<CI_ENTRYPOINT>`)** stays mandatory.
- **Session Scratch Dir**: Generate `<session-dir>` via `orchestune agent scratch create <artifact> <issue-or-task>` ([references/scratch.md](references/scratch.md)).
- **Preflight & Backend (Step 0)**: Run `<PREFLIGHT_CHECK_COMMAND>` and check `gh auth status` / GitHub MCP. Fix one backend (`gh` CLI or MCP) in `<session-dir>/implementation-plan.md`.

## Initial Footprint (Before Issue Creation or Claim)

List expected files in Step 1 and declare Footprint YAML in Step 2 (or verify/fix existing Issue YAML before claim) per [Initial Footprint Procedure](references/worktree.md#initial-footprint-procedure).

## Development Steps

| Step | Item | Summary / Command | Reference |
| :--- | :--- | :--- | :--- |
| **0** | **Preflight** | Run `<PREFLIGHT_CHECK_COMMAND>`, check `gh auth status`/MCP, lock backend. If already satisfied before claim, run `not-needed` below and exit. | - |
| **1** | **Plan & Footprint** | Write `<session-dir>/implementation-plan.md` (preflight, backend, reviewer bot, design, initial footprint), resolve reviewer, and get approval (interactive). | - |
| **2** | **Issue & Footprint** | File new Issue with Footprint YAML, or verify/fix existing Issue footprint before claim. | - |
| **2.5** | **Worktree** | Verify initial footprint, then `orchestune agent claim <issue_number> --apply` unless already in the task worktree. | [references/worktree.md](references/worktree.md) |
| **3–9** | **TDD & Local CI** | Reproducer, baseline, Red/Green TDD, local CI (`<CI_ENTRYPOINT>`). | [references/tdd.md](references/tdd.md) |
| **10** | **PR Creation** | Fill PR template into `<session-dir>/pr-body.md` and submit via selected backend. | [references/pr.md](references/pr.md) |
| **11** | **Automated LLM PR Review** | Single-process `wait_for_review.py` loop, judge all current sources, post `review-reply.md` as PR comment. | [references/review-loop.md](references/review-loop.md) |
| **12** | **Outcome Declaration** | Run `orchestune agent complete` with `--reviewer` and `--review-reply` from the task worktree. | - |

### Completion commands

With stale-read gate enabled, pass `--read-evidence <session-dir>/read-evidence.json` on `done` (bound to reviewed HEAD; rerun CI and review if HEAD advances):

```bash
orchestune agent complete --apply --issue <N> --result not-needed
orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <claude|codex|skip> --review-reply <session-dir>/review-reply.md
orchestune agent complete --apply --issue <N> --result blocked --reason <REASON>
```

`done` and `blocked` require an existing claim; `complete` preserves the worktree and hands off to GC.
