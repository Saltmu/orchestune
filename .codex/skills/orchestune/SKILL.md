---
name: "orchestune"
description: "Single entry-point skill for a 'big rock' (large task): decompose it into subtasks, validate the dependency DAG, iterate with the user until approved, then hand off to orchestune-provision for Issue creation (and optionally orchestune-dispatch when explicitly requested)."
version: "1.0.0"
category: "Development"
input_schema:
  type: "object"
  properties: {}
output_schema:
  type: "object"
  properties: {}
---

# Orchestune Core Skill

Before taking any actions for this skill, read and follow all instructions in the canonical skill definition:
[skills/orchestune/SKILL.md](../../skills/orchestune/SKILL.md)
