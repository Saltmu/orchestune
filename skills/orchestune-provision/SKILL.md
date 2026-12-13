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

This skill takes an approved collision-safe `<plan-path>` from the `orchestune` skill and files each subtask as a GitHub Issue via the `orchestune provision` CLI, wiring up the parent/child and dependency relationships.

This is the **initial-generation** workflow. It must not be used to replace an
already provisioned, unstarted decomposition generation or to synchronize
existing Issue text. For that distinct responsibility, use `orchestune replan`
with a read-only preview followed by its explicit `--confirm-preview` token;
the replan workflow retires only safe old Issues and preserves their history.

> [!NOTE]
> **User-Facing Response Language**:
> While this skill instruction is written in English, all user-facing explanations, plans, questions, and responses must use the user's preferred language (e.g., Japanese if the user interacts in Japanese or matches the user's environment). The language of this instruction document must not determine the output language.

## Trigger conditions

**This is not normally a skill users invoke directly.** The [orchestune skill](../orchestune/SKILL.md) loads it internally as a handoff once a decomposition plan has been approved.

As an exception, a human may load this skill directly if they only want to manually run Issue provisioning against an unfiled `<plan-path>`. The path must follow the collision-safe `.orchestune/tmp/decomposition-<issue-or-task>-<UTC timestamp>-<random>/decomposition-plan.md` convention defined by the `orchestune` skill.

## Prerequisites

* The `orchestune` CLI tool (`orchestune provision`, `orchestune doctor`) must be installed on the system.
* Run `orchestune doctor --fix` before provisioning starts to confirm `gh` authentication and the required labels exist (see step 1).

## Workflow: Issue provisioning

Filing Issues from `<plan-path>` is fully codified into the `orchestune provision` command (#306). Given an approved plan, provisioning is a deterministic transformation — no agent needs to interpret the procedure.

1. **Pre-flight**: Run `orchestune doctor --fix` to confirm `gh` authentication and the presence of the required labels (`status:*`, `priority:*`, `risk:flagged`, `progress:partial`, `not-needed-review:*`), filing any that are missing. If it fails (exit 1), stop here and follow its guidance (e.g. set up authentication) before retrying.
2. **Preview**: For a plan with any `issue_source: adopted` subtasks, follow [the live adoption workflow](#live-preview-and-apply-for-adopted-child-issues) for steps 2 and 3. For a plan with only `derived` subtasks, use the offline preview and apply below. A confirmation token is only required for plans that adopt child Issues.
   ```bash
   orchestune provision --plan <plan-path>
   # Or when adopting a pre-existing plain issue for the first time:
   # orchestune provision --plan <plan-path> --parent-issue <N>
   ```
   This prints each Issue's title, labels, and body that would be created, without writing to GitHub.
3. **Provision**: If it looks right, apply it for real.
   ```bash
   orchestune provision --apply --plan <plan-path>
   # Or when running in an external project without repository templates:
   # orchestune provision --apply --plan <plan-path> --template <path-to-skill>/resources/issue_template.md
   ```
   This files the parent Issue (`[EPIC] <title>`) from `title`, then files each subtask Issue in the topological order of `<plan-path>`'s `depends_on`, setting the `--parent`/`--blocked-by`-equivalent relationships via `gh issue edit --set-parent`/`--add-blocked-by`. Each filed Issue number is written back into the plan's frontmatter (`parent_issue_number`, and each subtask's `issue_number`) as it's created. Once all subtasks are resolved (created or reused), the plan is projected into a lightweight manifest (`plan_format: manifest-v1`, omitting prose and footprints for provisioned entries) and synchronized in a single step into the parent Issue's body under `<!-- orchestune:decomposition-plan -->`. Preflight checks ensure the projected manifest fits within GitHub's 65,536-character limit before any issues are created or modified, preventing partial provisioning overflows. **Idempotent and resumable from a partial failure**: a subtask whose `issue_number` is already set, or whose `subtask_id` matches a Footprint YAML block embedded in an existing child Issue under the parent, is not recreated — the existing Issue number is reused as-is. Each subtask Issue's Footprint YAML also always embeds the parent number (`parent_issue_number`), so even in a degraded environment where `add_sub_issue`/`set_blocked_by` fails (e.g. no native-relationship support), a `--parent-issue`-mode Dispatcher can still discover the target Issue via this body metadata, and `orchestune provision` itself completes without aborting (degraded subtasks are reported via `ProvisionResult.degraded_subtask_ids`). See the docstrings in `orchestune/provisioning.py` and `docs/ja/usage.md` for the exact derivation rules (label rules, template placeholder substitution using `.github/issue_template.md` or bundled `resources/issue_template.md`, etc.).

   **Attaching to a pre-existing EPIC Issue**: if the parent Issue already has the Orchestune EPIC format (`[EPIC] ` prefix and parent marker in its body), specifying `parent_issue_number: <N>` and `parent_issue_source: adopted` in the plan frontmatter is sufficient. If the existing Issue is not yet an Orchestune EPIC, the first provision run requires `--parent-issue <N>` on the command line (including in preview):
   ```bash
   orchestune provision --apply --plan <plan-path> --parent-issue <N>
   ```
   The target Issue is normalized in place if it doesn't already look like an Orchestune EPIC (a `"[EPIC] "` title prefix and parent marker are added as needed, preserving its existing content) — no title match against the plan's `title` is required. The command writes `parent_issue_source: adopted` into `<plan-path>`, so **subsequent runs no longer require `--parent-issue` to be re-passed**; they will automatically reuse the adopted parent and existing child issues. If an adopted parent issue does not exist, provisioning aborts with an error rather than silently creating a duplicate parent.

   **Restoring a lost plan file from parent**: if `<plan-path>` was lost (e.g. after worktree cleanup), create a fresh unique session directory and restore it directly from the parent Issue and child Issues (child Issue bodies are the canonical source of truth for provisioned subtask prose and Footprints, while unprovisioned subtasks retain parent values):
   ```bash
   orchestune provision --apply --restore-plan <parent_number> --plan <plan-path>
   # Or when using a custom issue template:
   # orchestune provision --apply --restore-plan <parent_number> --plan <plan-path> --template <template-path>
   ```
   Restoration validates structural consistency between parent and children, checks for concurrent edits, and fails closed without damaging existing files if issues or templates mismatch. For adopted children, it verifies the adoption marker and Footprint against the parent manifest and restores `issue_source: adopted` and the Footprint data from the child.
4. **Return the list of provisioned Issues to the [orchestune skill](../orchestune/SKILL.md)**, for it to report to the user (default) or hand off to [orchestune-dispatch](../orchestune-dispatch/SKILL.md) when explicitly requested.

### Live preview and apply for adopted child Issues

1. Run `orchestune provision --plan <plan-path>` for a live preview. Pass `--parent-issue <P>` if the selected parent is an existing ordinary Issue being adopted for the first time.
2. Review the target Issue numbers, proposed Footprint and `<!-- orchestune:adopted-subtask-v1 {...} -->` marker, labels, and dependencies. Resolve any blocking problems and rerun the preview. When the preview shows `Confirm token` with a `provision-adopt-preview-v1:sha256:<hash>` value, present the proposed changes to the user for approval.
3. Apply with `orchestune provision --apply --plan <plan-path> --confirm-preview <token>`, using the same parent option as in the preview. Apply rechecks live state before writing. If the token no longer matches, get a fresh preview and review its changes before applying.
4. Adoption preserves each child Issue's title, original body content, comments, and existing labels. It appends Footprint YAML and the adoption marker, adds the planned labels, sets parent and dependency links, and records the child as `issue_source: adopted` in the parent manifest. On retry, matching adoption metadata is reused.

### Fallback for environments without `gh` (manual filing)

For plans that adopt child Issues, use the CLI so preview and apply can validate the live snapshot. The manual filing steps below cover derived child Issues.

`orchestune provision` calls the `gh` CLI internally. In an environment where `gh` itself can't be installed or authenticated, use the GitHub MCP server, or guide the user through manual filing via the Web UI instead. In that case, replicate the following mapping by hand:

* Parent Issue: file it with the title `[EPIC] <title>` from `<plan-path>`'s `title`, then write the resulting number back into `parent_issue_number`.
* Each subtask Issue: fill `.github/issue_template.md`'s placeholders (`{{subtask_id}}`, `{{subtask_id_yaml}}`, `{{description}}`, `{{overview}}`, `{{proposed_changes}}`, `{{acceptance_criteria}}`, `{{verification_plan}}`, `{{footprint}}`, `{{symbols}}`, `{{depends_on}}`, `{{parent_issue_number}}`) from the subtask's fields, then write the resulting number back into that subtask's `issue_number`. `{{subtask_id}}` is for display use (headings, etc. — the raw value), while `{{subtask_id_yaml}}` is for use inside the Footprint YAML block only (a YAML-scalar-quoted value that's safe even for IDs containing `:` or `#`) — always use the correct one for its context. `{{parent_issue_number}}` is the parent Issue's number (`null` if not yet resolved); don't omit it, since it's the required fallback the Dispatcher uses to discover child Issues in environments where native relationships aren't available.
* **Always set labels**: `dispatch_cycle._group_by_status` never picks up an Issue that has no status label (`status:queued`/`status:blocked`/etc.), so forgetting to label a subtask means it's never dispatched, permanently. Set `status:queued` if `depends_on` is empty or every dependency is already done, otherwise `status:blocked`. Also always set `priority:{subtask.priority}` (from `<plan-path>`'s `priority`; `medium` if unset), and `risk:flagged` if `risk` is true (these derivation rules mirror `_derive_labels` in `orchestune/provisioning.py`).
* Filing Issues via the GitHub MCP may not be able to set native `blocked_by`/`parent` relationships. Even so, always preserve Footprint YAML's `depends_on` — the Dispatcher uses this value for dependency resolution and for restoring branch stacking during self-healing. If you want the GitHub-native relationships visible too, add them after filing via the Web UI or `gh issue edit --set-parent`/`--add-blocked-by`.
