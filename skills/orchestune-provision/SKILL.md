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

Files an approved `<plan-path>` from [orchestune](../orchestune/SKILL.md) as
parent and child GitHub Issues with Footprint metadata and dependency links via
`orchestune provision`. This is the **initial-generation** workflow; to replace
an already-provisioned unstarted generation or sync edited Issue text, use
`orchestune replan` (preview + `--confirm-preview`).

> [!NOTE]
> Instructions are in English; write all user-facing explanations, previews,
> and replies in the user's preferred language.

## Trigger Conditions & Prerequisites

- Loaded internally by [orchestune](../orchestune/SKILL.md) after plan approval,
  or invoked directly only for an unfiled `<plan-path>` under
  `.orchestune/tmp/decomposition-<issue-or-task>-<UTC timestamp>-<random>/decomposition-plan.md`.
- Requires `orchestune` CLI (`orchestune provision`, `orchestune doctor`).

## Workflow: Issue Provisioning (`gh` backend)

1. **Pre-flight**: Run `orchestune doctor --fix` to verify `gh` auth and create
   missing required labels (`status:*`, `priority:*`, `risk:flagged`,
   `progress:partial`, `not-needed-review:*`). On exit 1, resolve auth first (or
   use [Connector-Driven Provisioning](#connector-driven-provisioning-without-gh)
   when `gh` is unavailable).
2. **Preview**: For plans with `issue_source: adopted` subtasks, follow
   [Adopted child Issues](#live-preview-and-apply-for-adopted-child-issues) for
   steps 2–3. For `derived`-only plans, run an offline preview:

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

   - Creates/reuses parent `[EPIC] <title>` and child Issues in topological
     order, writes Issue numbers back into `<plan-path>`, and syncs `manifest-v1`
     into the parent body. Re-runs are idempotent and resumable (see
     `docs/en/usage/planning-and-provision.md`).
   - **Adopting an existing parent Issue**: if already an EPIC,
     `parent_issue_number: <N>` + `parent_issue_source: adopted` in frontmatter
     suffices; otherwise pass `--parent-issue <N>` on the first preview/apply.
   - **Restoring a lost `<plan-path>`**: create a fresh scratch dir and run
     `orchestune provision --apply --restore-plan <parent_number> --plan <plan-path>`
     (optional `--template <template-path>`). Fails closed on structural
     mismatches or concurrent edits.
4. **Return provisioned Issues** to [orchestune](../orchestune/SKILL.md) to
   report to the user (default) or hand off to
   [orchestune-dispatch](../orchestune-dispatch/SKILL.md) when requested.

### Live Preview and Apply for Adopted Child Issues

1. Run `orchestune provision --plan <plan-path>` (adding `--parent-issue <P>`
   if adopting a non-EPIC parent for the first time).
2. Present target Issue numbers, proposed Footprint YAML,
   `<!-- orchestune:adopted-subtask-v1 {...} -->` marker, labels, dependencies,
   and `Confirm token` (`provision-adopt-preview-v1:sha256:<hash>`) for approval.
3. Apply with `orchestune provision --apply --plan <plan-path> --confirm-preview <token>`
   (preserving `--parent-issue` if used). On token rejection from live changes,
   re-run preview and re-confirm. Adoption preserves each child's title,
   original body, comments, and existing labels.

## Connector-Driven Provisioning Without `gh`

When `gh` is unavailable or unauthenticated, load
[references/connector-v2.md](references/connector-v2.md) and follow the
`schema_version: 2` envelope flow (`--connector-preview-json`,
`--connector-reconcile-json`, `--connector-verify-json`).

Fail-closed boundaries:
- **Never** fall back to ad-hoc manual filing or store tokens/credentials.
- **Adopted child plans are unsupported**; stop before approval and use `gh`
  (existing-parent adoption is supported via a complete v2 `ObservationEnvelope`).
- **No pre-approval writes**: require explicit approval of a complete `preview`
  (never `draft_preview`), retain `approval_digest` independently from
  `<plan-json>`, and stop immediately on incomplete/invalid observations or
  `stopped` reconcile responses.
