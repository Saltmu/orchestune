---
name: "orchestune-worker"
description: "Pull-side worker skill for participating machines/clones to claim eligible tasks via `orchestune agent claim --next`, delegate implementation to repo skills, and report completion."
version: "1.0.0"
category: "Development"
input_schema:
  type: "object"
  properties:
    parent_issue_number:
      type: "integer"
      description: "Optional parent EPIC issue number to pull eligible child tasks from. When omitted, auto-discover across open EPIC issues via `--any-parent`."
    parent_labels:
      type: "array"
      items:
        type: "string"
      description: "Optional EPIC labels to filter on when `parent_issue_number` is omitted (passed as repeatable `--parent-label`)."
    ttl_seconds:
      type: "integer"
      description: "Optional remote lease TTL in seconds (recommended: `3600` for ephemeral/scheduled Web AI sessions; CLI default: `14400`)."
    max_tasks:
      type: "integer"
      description: "Optional maximum number of tasks to execute sequentially (default: 1)."
output_schema:
  type: "object"
  properties:
    status:
      type: "string"
      description: "Final worker status (completed, no_eligible_task, conflict, or error)."
    issue_number:
      type: "integer"
      description: "Claimed child issue number, if any."
---

# Orchestune Worker Skill (Pull Mode)

Before taking any actions for this skill, read and follow all instructions in the canonical skill definition:
[skills/orchestune-worker/SKILL.md](../../../skills/orchestune-worker/SKILL.md)
