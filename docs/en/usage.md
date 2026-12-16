# Usage & Command Reference

[English](usage.md) | [日本語](../ja/usage.md)

> **Documentation Layers**: [Quickstart](quickstart.md) (try in 5 minutes) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | **Reference** ([Setup Guide](setup.md) / **Usage & Command Reference (you are here)**)

## Command Group Guides

Detailed CLI options, schemas, and operational procedures are organized by command group:

| Guide | Commands & Topics |
| :--- | :--- |
| [Planning, Provisioning & DAG Validation](usage/planning-and-provision.md) | Decomposition Plan schema, `orchestune provision`, `orchestune-dag`, `orchestune replan`, `orchestune remediate` |
| [Dispatch, Integration & Monitoring](usage/dispatch-and-integration.md) | `orchestune-dispatch`, integration & review gates, launch control defaults, `orchestune status` |
| [Claim, Workflow Gates, Completion & GC](usage/claim-and-complete.md) | `orchestune agent claim`, `orchestune agent complete`, `orchestune agent workflow next`, `orchestune agent workflow check`, `orchestune gc` |
| [Recovery & Runtime Maintenance](usage/recovery-and-maintenance.md) | `orchestune recover`, `orchestune maintenance` (`compact` / `prune`) |
| [Local Execution & Launch Context](usage/local-and-context.md) | `orchestune local`, `orchestune agent context`, `orchestune config`, `orchestune agent scratch` |

## Preview and apply quick reference

The behavior of a command run with no extra option, and the option that switches between preview and apply, differ by command. Check this table before running one.

| Command | With no option | Switching option |
| :--- | :--- | :--- |
| `orchestune agent claim` | Preview | `--apply` to apply |
| `orchestune agent complete` | Preview | `--apply` to apply |
| `orchestune gc` | Preview | `--apply` to apply |
| `orchestune provision` | Preview | `--apply` to apply |
| `orchestune dispatch` | Preview | `--apply` to apply |
| `orchestune skills install` | Applies | `--dry-run` to preview |
| `orchestune skills update` | Applies | `--dry-run` to preview |
| `orchestune skills uninstall` | Applies | `--dry-run` to preview |
| `orchestune replan` | Preview | `--apply` to apply (`--confirm-preview <token>` is also required) |
| `orchestune remediate` | Preview | `--apply` to apply (`--confirm-preview <token>` is also required) |
| `orchestune recover` | Preview | `--apply` to apply |
| `orchestune maintenance compact` | Preview | `--apply` to apply |
| `orchestune maintenance prune` | Preview | `--apply` to apply |
| `orchestune review retry` | Preview | `--apply` to apply |
| `orchestune review override` | Preview | `--apply` to apply |

- A preview shows the result without changing Git refs, GitHub, or the ledger. Dispatch preview also saves local results and creates a report directory and lock ([Dispatch & Integration §1](usage/dispatch-and-integration.md#1-running-the-dispatcher-orchestune-dispatch)).
- The `orchestune-dispatch` command takes the same options as `orchestune dispatch`.
- Only `skills` uses `--dry-run`. The commands that preview by default use `--apply` to make changes.
- A command not in this table has no option that switches between preview and apply.

Add `--apply` to mutating calls in existing Actions workflows and scripts. Remove the former `--no-apply` flag from preview calls. You can remove the legacy TOML `apply` key. The CLI flag determines whether to apply.

## Bundling existing Issues under an EPIC

Use an initial provisioning plan to adopt existing open Issues as child tasks. Each adopted subtask has `issue_source: adopted` and a positive `issue_number`. A plan can also include new tasks with `issue_source: derived`, the default.

```bash
session_dir=$(orchestune agent scratch create decomposition backlog-bundle)
plan="$session_dir/decomposition-plan.md"
orchestune provision --init-from-issues 101,102 --plan "$plan"
# Edit the title, Footprint metadata and dependencies in "$plan".
uv run orchestune-dag --plan "$plan"
orchestune provision --plan "$plan"
# After reviewing the proposed changes, replace <token> with the Confirm token value.
orchestune provision --apply --plan "$plan" --confirm-preview '<token>'
```

The draft command reads GitHub and writes a local file at an unused path. It fills in the Issue numbers and titles and leaves `footprint`, `symbols`, and `depends_on` empty for you to complete. To use an existing ordinary Issue as the parent, add `--parent-issue 100` to draft generation, preview, and apply.

The live preview shows the target Issues, the proposed Footprint YAML and adoption marker, and the labels to add. Proceed when the preview reports no blocking problems and provides a `provision-adopt-preview-v1:sha256:<hash>` token. Plans containing only `derived` children use the usual preview without a token. On apply, adoption preserves the title, original body content, comments, and existing labels of each child. It appends the Footprint YAML and `<!-- orchestune:adopted-subtask-v1 {...} -->` marker, adds planned labels, and sets parent and dependency links.

Provisioning rejects missing or closed Issues, duplicate targets, an EPIC used as a child, and Issues attached to a different parent. It also rejects an active claim or remote lease, conflicting lifecycle labels, or any of `status:in-progress`, `status:done`, `status:not-needed`, and `status:blocked-human-review`. Footprint or marker conflicts, unresolved external `blocked_by` relationships, and parent or child bodies that would exceed 65,536 characters also block apply. If the confirmation token no longer matches the plan and live state, repeat the preview and review the changes before applying.

To recover the plan, create a fresh scratch directory and run `orchestune provision --restore-plan 100 --apply --plan "$plan"` with the actual parent number and fresh destination. Restoration validates the adopted child's marker and Footprint and restores its `issue_source: adopted` entry.

| Command | When to use it |
| :--- | :--- |
| `orchestune provision` | Create the initial plan's Issues, adopt existing ordinary Issues, or mix both in one plan. |
| `orchestune remediate` | Add review follow-ups or integration bug fixes to an EPIC with a provisioned plan. |
| `orchestune replan` | Replace a provisioned generation whose work has yet to start. |

## Daily development flow

The flow for one Issue. For command details see [Claim, Workflow Gates, Completion & GC](usage/claim-and-complete.md) (`claim`, `complete`, `gc`).

```bash
orchestune agent claim <N>   # validate before starting (optional)
orchestune agent claim --apply <N>              # start and create the worktree
# implement, run local CI, open the PR and handle review in the worktree
orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <claude|codex|skip> --review-reply <session-dir>/review-reply.md
gh pr merge <PR> --merge --delete-branch   # merge from the primary checkout
orchestune gc          # inspect which reservations are released
orchestune gc --apply                     # release the reservations
```
