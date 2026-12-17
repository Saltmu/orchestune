---
name: "orchestune-provision"
description: "Internal follow-up skill invoked by orchestune once a decomposition plan is approved: creates GitHub Issues for each subtask using the orchestune provision CLI (or connector-driven preview/reconcile/verify)."
version: "2.0.0"
category: "Development"
input_schema:
  type: "object"
  properties: {}
output_schema:
  type: "object"
  properties: {}
---

# Orchestune Provision Skill

Files an approved `<plan-path>` from the [orchestune skill](../orchestune/SKILL.md)
as parent and child GitHub Issues with Footprint metadata and dependency links
via `orchestune provision`.

This is the **initial-generation** workflow. Do not use it to replace an
already-provisioned unstarted generation or sync edited Issue text — use
`orchestune replan` (preview + `--confirm-preview`) instead.

> [!NOTE]
> **User-Facing Response Language**: Instructions are in English; write all
> user-facing explanations, previews, and replies in the user's preferred language.

## Trigger Conditions

- Normally loaded internally by [orchestune](../orchestune/SKILL.md) after plan
  approval.
- May be invoked directly only to provision an unfiled `<plan-path>` under
  `.orchestune/tmp/decomposition-<issue-or-task>-<UTC timestamp>-<random>/decomposition-plan.md`.

## Prerequisites

- `orchestune` CLI (`orchestune provision`, `orchestune doctor`) is installed.

## Workflow: Issue Provisioning (`gh` backend)

1. **Pre-flight**: Run `orchestune doctor --fix` to verify `gh` auth and create
   missing required labels (`status:*`, `priority:*`, `risk:flagged`,
   `progress:partial`, `not-needed-review:*`). On exit 1, stop and resolve auth
   first.
2. **Preview**:
   - If the plan has any `issue_source: adopted` subtasks, follow
     [Adopted child Issues](#live-preview-and-apply-for-adopted-child-issues)
     for steps 2–3.
   - For `derived`-only plans, run an offline preview:

   ```bash
   orchestune provision --plan <plan-path>
   # First time adopting an existing non-EPIC Issue as parent:
   # orchestune provision --plan <plan-path> --parent-issue <N>
   ```

3. **Apply**:

   ```bash
   orchestune provision --apply --plan <plan-path>
   # External repo without .github/issue_template.md:
   # orchestune provision --apply --plan <plan-path> --template <path-to-skill>/resources/issue_template.md
   ```

   - Creates/reuses the parent `[EPIC] <title>` and child Issues in topological
     order, writes Issue numbers back into `<plan-path>`, and syncs the
     `manifest-v1` index into the parent body. Re-runs are idempotent and
     resumable (see `docs/en/usage/planning-and-provision.md` for derivation
     and degraded-environment details).
   - **Adopting an existing parent Issue**: if the target is already an EPIC,
     `parent_issue_number: <N>` + `parent_issue_source: adopted` in frontmatter
     suffices. Otherwise pass `--parent-issue <N>` on the first preview and
     apply; the CLI normalizes it in place and writes `parent_issue_source:
     adopted` so later runs reuse it automatically.
   - **Restoring a lost `<plan-path>`**: create a fresh scratch directory and
     run:

     ```bash
     orchestune provision --apply --restore-plan <parent_number> --plan <plan-path>
     # Optional custom template: --template <template-path>
     ```

     Fails closed on structural mismatches or concurrent edits.
4. **Return provisioned Issues** to [orchestune](../orchestune/SKILL.md) to
   report to the user (default) or hand off to
   [orchestune-dispatch](../orchestune-dispatch/SKILL.md) when explicitly
   requested.

### Live Preview and Apply for Adopted Child Issues

1. Run `orchestune provision --plan <plan-path>` (adding `--parent-issue <P>`
   if adopting a non-EPIC parent for the first time).
2. Present the target Issue numbers, proposed Footprint YAML and
   `<!-- orchestune:adopted-subtask-v1 {...} -->` marker, labels, dependencies,
   and `Confirm token` (`provision-adopt-preview-v1:sha256:<hash>`) for user
   approval.
3. Apply with the same parent flag:

   ```bash
   orchestune provision --apply --plan <plan-path> --confirm-preview <token>
   ```

   If live state changed and the token is rejected, re-run preview and re-confirm.
   Adoption preserves each child's title, original body, comments, and existing
   labels.

## Connector-Driven Provisioning Without `gh` (Derived Subtasks)

When `gh` is unavailable or unauthenticated, **never** fall back to ad-hoc manual
filing or store tokens/credentials. Use the approved machine-readable connector
plan, reconcile loop, and final verification commands. Adopted **child** plans are not supported by connector provisioning; stop before
approval and use the `gh` CLI for those plans. Existing-parent
(`--parent-issue <N>` / `parent_issue_source: adopted`) plans are supported by
passing `--observation-json <obs-json>` (with explicit `observed_parent`,
`observed_children`, and `observation_complete: true`) to
`--connector-preview-json`.

### 1. Generate Preview JSON (Before Approval)

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  [--observation-json <obs-json>] [--observed-repo <owner/repo>] \
  [--template <template-path>] [--capability <cap>] [--observation-incomplete]
```

Present `repo`, `parent`, `approval_digest`, `operations`, `missing_capabilities`,
and `blocking_reasons` to the user. Wait for explicit approval before any GitHub
write.

### 2. Freeze Approved Plan JSON

After explicit approval, emit the approved plan JSON using the exact digest shown
to the user and save it under the session scratch directory (`<plan-json>`):

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  [--observation-json <obs-json>] --observed-repo <owner/repo> --approved \
  --expected-digest <approval_digest> [--template <template-path>] [--capability <cap>]
```

- Fails closed (exit 1) if `repo_mismatch`, `observation_incomplete`,
  `parent_only_subtasks`, or `approval_digest_mismatch` occurs.
- Never combine `--connector-preview-json` with `--apply`, `--restore-plan`, or
  `--init-from-issues`.

### 3. Reconcile & Execute One Action at a Time (Including Resume After Interruption)

Save the host connector's live state snapshot into `<obs-json>` under the session
scratch directory (`observed_repo`, `observation_complete`, `observed_parent`,
`observed_children`, `sub_issue_numbers`, `blocked_by_edges`,
`available_capabilities`, `relationship_outcomes`, `expected_parent_snapshot`,
`plan_frontmatter`), then run:

```bash
orchestune provision --connector-reconcile-json --plan-json <plan-json> --observation-json <obs-json>
```

Inspect `status` (`ready` | `complete` | `stopped`) and `next_action`:
- `ready`: execute **only** `next_action.kind` (`create_parent`,
  `normalize_parent`, `add_parent_label`, `create_subtask`, `link_sub_issue`,
  `link_blocked_by`, or `sync_parent_plan`) via the host GitHub connector, refresh
  `<obs-json>` with the updated live state, and repeat.
- `complete`: proceed to final verification.
- `stopped` (exit 1): stop immediately, report `stop_reasons`, and do not write
  further (never overwrite externally modified parent content or duplicate an
  existing subtask).
- **Resume after interruption**: re-observe the live GitHub state into `<obs-json>`
  and re-run `--connector-reconcile-json`; already-created parent/subtasks are
  reused idempotently and missing links or manifest sync resume from the exact
  next step.

### 4. Final Verification

```bash
orchestune provision --connector-verify-json --plan-json <plan-json> --observation-json <obs-json> \
  [--template <template-path>]
```

Read `classification` (`complete` | `degraded` | `incomplete`) and report it to
the user along with `parent_issue_number`, `registered_subtask_numbers`, `issues`,
and `resume_point`:
- `complete`: parent body preserved, manifest present, restoration check passed,
  and all native relationships verified.
- `degraded`: all Issues and manifest are present, but optional native
  relationships (`sub_issue:write` / `blocked_by:write`) are **unsupported**
  by the connector; report `unsupported_sub_issues` and `unsupported_blocked_by`.
- `incomplete` (exit 1): provisioning is unfinished — including transient or
  permanent native relationship write failures (`relationship_write_failed` /
  `failed_relationships`). Stop and report `issues`, `failed_relationships`, and
  `resume_point`; do not claim provisioning succeeded.
