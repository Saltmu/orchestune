---
name: "orchestune-provision"
description: "Internal follow-up skill invoked by orchestune once a decomposition plan is approved: creates GitHub Issues for each subtask using the orchestune provision CLI (or manual fallback)."
version: "1.0.0"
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

## Workflow: Issue Provisioning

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

### Fallback Without `gh` (Manual Filing, Derived Subtasks Only)

Adopted child plans require the CLI for live snapshot validation. For derived
subtasks when `gh` cannot be used, file via GitHub MCP or Web UI:

- **Parent Issue**: title `[EPIC] <title>`; record its number in
  `parent_issue_number`.
- **Child Issues**: fill `.github/issue_template.md` placeholders from each
  subtask and write back `issue_number`. Use `{{subtask_id}}` for headings,
  `{{subtask_id_yaml}}` inside the Footprint YAML block, and always populate
  `{{parent_issue_number}}` (required fallback for parent discovery).
- **Mandatory labels**: `status:queued` if `depends_on` is empty (or all deps
  done), else `status:blocked`; `priority:<priority>` (default `medium`);
  `risk:flagged` when `risk: true`. Unlabeled Issues are never picked up.
- **Dependencies**: preserve `depends_on` in Footprint YAML even if native
  GitHub parent/blocked-by links cannot be set via MCP.
