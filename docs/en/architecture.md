# Architecture & Design

This document explains how Orchestune builds conflict-free parallel tasks, drives agents autonomously, and integrates their changes safely — covering its system structure, core design principles, and module boundaries.

## How to read this document

| If you want to know | Read |
| --- | --- |
| The overall flow | [1. System Overview](#1-system-overview) |
| Why the design is the way it is | [2. Core Design Principles](#2-core-design-principles) |
| How each subsystem works | [3. Major Subsystems Overview](#3-major-subsystems-overview) and its linked detail documents |
| Where a module belongs and what it may import | [4. Module Layers & Package Boundary](#4-module-layers--package-boundary) |
| `ledger`, ownership contracts, and shared package boundaries | [Shared Execution Ledger & Package Boundaries (ledger.md)](architecture/ledger.md) |
| The cycle report on the parent Issue and cycle timings | [Dispatch Cycle Reports & Timings (dispatch-cycle.md)](architecture/dispatch-cycle.md) |

---

## 1. System Overview

Orchestune treats GitHub as the single source of truth and puts a deterministic Python control engine in charge of orchestrating LLM implementation agents. A human is involved at exactly two points — the decomposition gate up front and the acceptance gate at the end — and everything in between runs autonomously.

```mermaid
graph TD
    HU1["Human: decomposition gate<br/>approve decomposition_plan.md"]
    HU2["Human: acceptance gate<br/>the only human click"]

    subgraph GH ["GitHub (Source of Truth)"]
        GI["Issues<br/>status:* / shared_contract:*"]
        GP["Child branches / child PRs"]
        PB["parent/issue-N"]
        MB["main"]
    end

    subgraph ENG ["Orchestune Engine (deterministic Python)"]
        L1["Forge / git_cli (L1)<br/>the only boundary running gh and git"]
        REC["State Recovery (L2)<br/>rebuild state from GitHub"]
        DAG["DAG Engine (L2)<br/>Precedence DAG + Conflict Graph"]
        DP["Dispatcher (L4/L3)<br/>scheduling, worktree creation, rebase"]
        IG["Integrator (L3)<br/>pre-merge CI, auto-integration, final PR"]
    end

    subgraph EX ["Agent Execution"]
        WT["Isolated git worktree (per child task)"]
        AG["AI coding agents<br/>Claude Code, etc."]
    end

    HU1 -->|approve| DAG
    GI -->|read labels and PR state| L1
    L1 -->|restore| REC
    REC -->|reconstruct run state| DP
    DAG -->|ready set + exclusions| DP
    DP -->|footprint / symbols| DAG
    DP -->|create worktree, launch task| AG
    AG -->|work in isolation| WT
    WT -->|commit / push / PR| GP
    GI -->|detect status:done label| IG
    IG -->|pre-merge CI in its own temp worktree| PB
    IG -->|auto-merge once CI passes| PB
    IG -->|auto-close child Issue| GI
    GP -->|detect a CI-passed, not-yet-complete dependency branch| DP
    DP -->|rebase the downstream in-flight branch onto that dependency branch| GP
    IG -->|all children done, open final PR| MB
    HU2 -->|review and merge| MB
```

- Every read and write between the engine and GitHub goes through the L1 adapters (`forge` / `git_cli`), enforced mechanically by CI ([§4.2](#42-invariants-enforced-by-ci)).
- The Integrator is triggered by a child Issue's `status:done` label rather than a child PR. Pre-merge CI runs in its own temporary worktree separate from agents' isolated worktrees; the engine never writes into an agent's workspace.

---

## 2. Core Design Principles

### 2.1 Design Goal: Quota Efficiency

Orchestune is built for individual developers and small teams operating under fixed AI usage quotas (session/weekly allowances) and limited desk hours. Every design decision follows from one optimization target: **maximize the finished, mergeable work produced per unit of quota consumed** (minimizing wall-clock time on a single small task is not the goal; prompting one agent directly is faster and cheaper there).

* **Rework is the main waste.** Merge conflicts, mis-scoped subtasks, and duplicated work burn quota twice. Conflict analysis, the shared-contract gate, and pre-merge CI trade a small up-front cost for avoided rework.
* **Parallelism is the mechanism, not the goal.** DAG construction finds safe parallelism so independent subtasks can consume quota concurrently without colliding.
* **Unattended operation converts parallelism into efficiency.** Gains materialize when runs proceed overnight or in stateless CI without waiting on a human — hence GitHub-backed self-healing, automatic child-level merges, and only two human gates.

<a id="determinism"></a>

### 2.2 Determinism: the LLM judges, Python owns the automated shared-state transitions

Because LLM calls consume scarce quota, Orchestune **spends LLM calls only where judgment cannot be replaced (decomposition, implementation, semantic review of an integration diff, and `status:not-needed` assessment) and handles everything else in deterministic Python** (label polling, DAG recomputation, local state rebuild, GC, and escalation).

The dividing line is **scope** — whose territory is written to:

| Actor | Writes to |
| --- | --- |
| **LLM** | Its isolated workspace (worktree and own branch) plus statements of judgment (Outcome Records, comments, PRs; or verifier verdict labels in the independent Cloud Routine review) |
| **Python** | **Shared state that advances automatically** (child-to-parent integration merges, Issue lifecycle, routine label transitions, dependency resolution, quota ledger updates) |
| **Human** | **The acceptance merge** (final PR from the parent branch into `main`; the "one human click") |

Worker implementation agents never mutate shared GitHub labels directly; even when a requirement is already met, they post an Outcome Record (`<!-- orchestune:outcome -->` with `result: not-needed`). The dedicated Cloud Routine verifier is the only exception that applies verdict labels as instructed, while Python always owns whether work enters shared state.

#### Deviation detection and bounded termination

Both LLM output and infrastructure can fail, so Orchestune enumerates each deviation point with deterministic detection and recovery:

| Deviation | Detection | Deterministic handling |
| --- | --- | --- |
| Bad decomposition (unestablished shared extension point) | [Shared-contract gate (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#5-ordinary-footprint-overlap-vs-the-shared-contract-gate) | Warning |
| Stale plan (declared `symbol` does not exist) | [AST symbol verification (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#6-reconciling-the-decomposition-plan-against-the-codebase-staleness-detection) | Neutral note in the Issue body |
| Bad declaration (change outside footprint) | Runtime deviation detection (`dispatch.locks.check_footprint_deviation`) | Conflict Graph recomputation (with exclusion rules and retry cap) |
| Infrastructure failure (local state lost) | — | [Rebuild from GitHub as the source of truth (state-recovery.md)](architecture/state-recovery.md#2-github-as-the-source-of-truth) |
| Agent self-report (`result: not-needed`) | Re-verification by a memoryless independent session (Cloud Routine target) | Deterministic close from Python via Outcome Record and status label |

All recovery loops are bounded; when automation cannot converge, the Issue moves to `status:blocked-human-review` and stops.

- **Bounded by default**: Conflict Graph recomputation retries, concurrent executions (`max-concurrent`), zombie/timeout requeues (`--max-task-reclaims`, default 3), and task timeouts (`task-timeout-seconds = 7200`, holding external slots until stop confirmation).
- **Integrator deadlines**: Dependency prep, CI, and per-parent cycles have deadlines. Confirmed timeouts retry at most `max-integration-timeout-retries` times from a GitHub-held count; unconfirmed stops, rollbacks, or writes are held for a human ([Integration §5](architecture/integration.md#bounded-execution)).
- **Opt-in caps**: Window launch caps (`max-launches-per-window`) and token caps (see [Usage & Command Reference](usage.md)).
- **Mechanical check**: `tests/test_architecture.py` enforces an explicit registry mapping finite retry/reclaim/review-timeout settings to their declared terminal behaviour.

> **Known gap (unobservable cloud token usage)**: `max_tokens_per_window` does not fire on cloud targets (`ClaudeCodeCloudRoutineDispatchTarget`, `CodexCloudDispatchTarget`) because no public polling API exposes cloud session consumption (`collect_usage` returns `None`). `recompute_count` / `forced_serial` / `launch_history` are persisted and outside this gap.

Orchestune's design goal is not automatic resolution in every case, but **either converging or halting in a state a human can act on**.

<a id="human-approval-points"></a>

### 2.3 Human Approval Points & Quality Gates

Human judgment is required at exactly two points:

1. **Decomposition Gate**: Review and approve `decomposition_plan.md` (subtask boundaries, footprints, dependencies) before dispatch begins.
2. **Acceptance Gate (the only human click)**: Review and merge the final `parent/issue-{N}` → `main` PR once all child Issues are closed (Orchestune then closes the parent Issue automatically).

Between these gates, child-level integration PRs, CI verification, rebases, and Issue closes proceed autonomously (`risk:flagged` is informational only). Full per-subtask history stays on GitHub, backed by cycle reports posted to the parent Issue on every applied dispatch cycle ([dispatch-cycle.md](architecture/dispatch-cycle.md)).

Mechanical and semantic safety are enforced by **pre-merge CI** plus a **two-tier review gate**:

- **Layer 1 (child PR review-evidence gate)**: The development skill runs the child PR review loop and records per-finding judgments; `orchestune agent complete --apply --result done` verifies that table against freshly acquired PR review state and reviewed SHA before storing evidence in the done Outcome Record (rejecting and posting nothing on failure).
- **Layer 2 (integration-PR semantic review gate)**: For multi-task integration PRs, the post-cycle `SemanticReviewCycleRunner` drives the semantic review and fix loop (default `required`) and the Integrator finalizes it (single-child integrations use the Fast-Path). On local CLI targets, fix agents run in a dedicated detached worktree managed by `dispatch.local_semantic_fix` and cleaned up on termination.
- Under the default `required` setting, any child lacking passing evidence for the exact merged commit halts integration (fail-closed) and moves the parent Issue to `status:blocked-human-review` (details: [integration.md](architecture/integration.md), operations: [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate)).

---

## 3. Major Subsystems Overview

Detailed specifications, mathematical models, and control flows live in dedicated subdocuments:

### 3.1 DAG Construction, Scheduling & Conflict Prevention
Details: [DAG Construction, Scheduling & Conflict Prevention (dag-and-scheduling.md)](architecture/dag-and-scheduling.md)

* **Dual-Graph Model**: Separates causal dependencies (`depends_on`) in the **Precedence DAG** from mutual exclusions (`footprint` / `symbols` / `shared_contract` overlaps) in the **Conflict Graph**.
* **Similarity & Conflict Analysis**: IDF-weighted Otsuka-Ochiai similarity metric (adapted from the Co-Coder paper).
* **Scheduling (#660) & Execution Profiles (#670)**: Multi-factor greedy scoring (critical path, successor release, cost/rework risk, token budget, aging) decides *when and which* tasks launch; abstract `Execution Profiles` (`deep-reasoning`, `fast-code`, etc.) deterministically resolve models and reasoning effort (`resolve_execution_profile` / `ExecutionSelection`) to decide *how* they run.
* **Shared-Contract Gates & AST Symbol Verification**: Proactive hotspot detection for unestablished extension points and non-blocking plan staleness checks.

### 3.2 Stateless CI & Self-Healing State Recovery
Details: [Stateless CI & Self-Healing State Recovery (state-recovery.md)](architecture/state-recovery.md)

* **GitHub as Single Source of Truth**: Rebuilds active and queued states from GitHub `status:*` labels and PR branches in ephemeral CI environments, with terminal reclaim caps (`task_reclaim_counts`, #512).
* **Repository Consistency Control Loop**: `ConsistencySupervisor` owns repair decisions, ordering, bounded retries, authoritative re-observation, and result aggregation, while typed executors guard mutations behind live preconditions (`off` / `shadow` / `repair` stages only this additional repository-wide loop).

### 3.3 Integration Pipeline, Auto-Rebase & Stale-Read Gate
Details: [Integration Pipeline, Two-Tier Branch Model & Auto-Rebase (integration.md)](architecture/integration.md)

* **Two-Tier Branch Model**: Long-lived `parent/issue-{N}` branches isolate automatic child merges and closes before opening the final PR. Optional advisory final acceptance review requests are handled by `integrator.final_acceptance_review` (L2, called by L3 `integrator.parent_completion`).
* **Auto-Rebase (stacking)**: Rebases a downstream in-flight branch only when the [shared stack-target policy](architecture/integration.md#dependency-target-fallback) returns **a single CI-passed, not-yet-effectively-complete dependency branch**. Without a target, rebase is skipped and launch falls back to `parent/issue-{N}` (or `origin/main` without a parent Issue).
* **Concurrency Control**: Same-machine file lock assumptions (#377), recommended GitHub Actions `concurrency` groups, and CAS defense-in-depth (#435).
* **Read Dependencies & Stale-Read Gate (`read_dependencies` / `stale-read-gate`)**: Connects the claim-start checkpoint, frozen `complete --read-evidence` Outcome, and integrated-reader snapshot to detect forward, in-attempt, and reverse read/write intersections. Intersections produce `candidate_stale` (not a semantic defect assertion) and flow into Layer-2 review; missing evidence or partial coverage remains `unknown`. `stale-read-gate` defaults to `advisory` (report only), with `off` (skip) and `required` (block parent update until coverage and Layer-2 validation complete). Covers recorded Git-tracked file dependencies only — not unobserved reads or serializability ([Closed Issue #490](https://github.com/Saltmu/orchestune/issues/490) is design background only).

<a id="dependency-cycle-context"></a>

### 3.4 CycleContext (Per-Cycle Session / Unit of Work)

`CycleContext` is the public Session / Unit of Work for one dispatch cycle, owning initial observations and confirmed in-cycle deltas while durable state remains in GitHub and `RunState`. `CycleQueries` (implemented by L2 `CycleTaskView`) and `CycleActions` (owning `RunState`, bound once to the context) share `_CycleState` so every phase observes and records through one consistent boundary.

- `record_*` APIs perform no external I/O and accept only confirmed caller facts (`record_transition` validates issue, target status, and execution claims before transition rules, and indeterminate launches are never exposed as definite).
- Callers re-query after `record_*` to observe changes. The dispatcher introduces neither a public `DispatchSnapshot` nor a cycle freeze point, distributed transaction, or automatic rollback.
- Detailed contracts: [Identity / Lifecycle / Policy & stack contract](architecture/dag-and-scheduling.md#dependency-three-layers) / [Record API postconditions](architecture/state-recovery.md#dependency-record-postconditions) / [Shared target policy & fallback](architecture/integration.md#dependency-target-fallback)

### 3.5 Dispatch Cycle Reports & Timings
Details: [Dispatch Cycle Reports & Timings (dispatch-cycle.md)](architecture/dispatch-cycle.md)

* Posts a summary of selected tasks, deviations, completions, and promotions to the parent Issue at the end of each applied dispatch cycle (#396), and records per-phase durations and `gh` attempt counts in `timings`.

### 3.6 Supporting Subsystems (Operations, Context & Interactive UI)

* **Shared Context Index (`context.*`)**: Collects finalized artifacts, builds a rebuildable SQLite index, and runs deterministic BM25 retrieval with budgeted context composition.
* **Local Trial (`local.*`)**: Runs plan approval → implementation → CI → separated-session review locally in a single repository without GitHub.
* **Maintenance & Compaction (`maintenance.*`, `ledger.*_compaction`)**: Single-owner-locked atomic compaction/archiving of `events.jsonl` and `run_state.json`, plus guarded pruning of old reports and scratch files.
* **Config Wizard & TUI (`config_wizard.*`, `tui.*`)**: Interactive `orchestune.toml` creation/editing and the shared Textual TUI foundation under optional `orchestune[tui]` (Concert Hall theme, ja/en i18n, and non-TTY / missing-extra fallback).

---

## 4. Module Layers & Package Boundary

`orchestune/__init__.py` declares the public API in `__all__`. Everything else is internal and may be renamed or removed without a deprecation cycle.

### 4.1 The five layers

Every module in `orchestune/` (except `orchestune/__init__.py`) belongs to exactly one layer and **may import only from its own layer or lower layers**.

**Table notation**: `pkg.*` stands for every module of top-level package `pkg` not listed individually elsewhere in the table (including `__init__` and subpackages); `name` stands for that single module (a bare package name is its `__init__`). Feature packages (`claim`, `complete`, `dispatch`, `read_dependencies`, etc.) are intentionally split across layers — bundling each feature's CLI (L4), workflow (L3), domain logic (L2), and contracts/DTOs (L0).

| Layer | Role | Modules |
| --- | --- | --- |
| **L4** | **Entrypoints**<br/>the modules that expose a `main()` | `claim.cli`, `cli`, `complete.cli`, `config_wizard.cli`, `context.cli`, `dag.cli`, `dispatch.dispatcher`, `dispatch.doctor.cli`, `dispatch.gc_cli`, `dispatch.review_cli`, `installer.cli`, `maintenance.cli`, `monitor`, `provisioning.cli`, `recovery.cli`, `remediation.cli`, `replan.cli`, `scratch.cli`, `workflow.cli`, `routing.cli`, `local.cli` |
| **L3** | **Workflows**<br/>dispatch cycle and integration pipelines | `claim.amend`, `claim.service`, `complete.service`, `complete.unclaimed`, `config_wizard.tui`, `config_wizard.wizard`, `dispatch.cycle.run`, `dispatch.cycle.actions`, `dispatch.cycle.consistency_adapters`, `dispatch.cycle.status_initialization`, `dispatch.cycle.context`, `dispatch.cycle.execution`, `dispatch.cycle.execution_contracts`, `dispatch.cycle.report`, `dispatch.cycle.state_changes`, `dispatch.gc_service`, `dispatch.phase.gc`, `dispatch.phase.rebase`, `dispatch.phase.reconciliation`, `dispatch.phase.scheduling`, `dispatch.loop`, `dispatch.queue`, `dispatch.postcycle`, `dispatch.pre_scheduling_integration`, `dispatch.reporting.report`, `installer.doctor`, `installer.engine`, `installer.migration`, `integrator`, `integrator.automerge_step`, `integrator.child_issue_close`, `integrator.coordinator`, `integrator.parent_completion`, `integrator.remote_ci_gate`, `integrator.review_gate`, `integrator.step_preflight`, `integrator.steps`, `integrator.types`, `maintenance`, `maintenance.prune`, `maintenance.stats`, `maintenance.sync`, `maintenance.sync_records`, `provisioning.flow`, `recovery.abandoned_in_progress`, `recovery.blocked_restart`, `recovery.external_service`, `recovery.plan_service`, `recovery.service`, `remediation.apply`, `replan.apply`, `local.service` |
| **L2** | **Domain**<br/>DAG construction, scoring, dispatch mechanics | `claim.*`, `complete.*`, `config_wizard.*`, `tui.*`, `config_schema`, `dispatch_profiles`, `execution_profiles`, `consistency.*`, `context.compose`, `dag.*`, `dependencies.*`, `dispatch.*`, `installer.*`, `integrator.*`, `issue_notice`, `issue_parsing`, `ledger.*`, `pr_link_notice`, `pr_link_notice_trust`, `provisioning.*`, `recovery`, `recovery.diagnose`, `recovery.plan_builder`, `recovery.external_completion`, `recovery.external_execution`, `recovery.release_review`, `remediation.*`, `replan.*`, `session_dirs`, `parent_status`, `status_snapshot`, `targets.*`, `task_branch_resolution`, `worktree_ops.*`, `workflow.stages`, `workflow.check`, `workflow.next`, `workflow.readers`, `workflow.guidance`, `routing.connector_observation`, `routing.decide`, `routing.observe`, `routing.target_resolution`, `local.*` |
| **L1** | **Adapters**<br/>the modules that run external developer tools | `forge.*`, `infra.*`, `local.agent`, `read_dependencies.git`, `read_dependencies.storage`, `read_dependencies.cross_epic_storage`, `context.fetch`, `context.storage` |
| **L0** | **Infra**<br/>pure DTOs and dependency-free helpers | `blocked_report`, `bounded_limit`, `branch_naming`, `claim`, `claim.contracts`, `claim.lease_contracts`, `claim.global_reservation_contracts`, `claim.global_reservation_rules`, `claim.global_reservation_gc`, `complete`, `complete.contracts`, `config_contracts`, `consistency.contracts`, `consistency.models`, `consistency.vocabulary`, `context.*`, `cycle_cache_contracts`, `dag`, `dag.models`, `dispatch`, `dispatch.config`, `dispatch.cycle`, `dispatch.cycle.events`, `dispatch.doctor`, `dispatch.doctor.models`, `dispatch.launch`, `dispatch.phase`, `dispatch.recovery`, `dispatch.queue_contracts`, `dispatch.reporting`, `dispatch.remote_lock_contracts`, `dispatch.reporting.progress`, `dispatch.result`, `dispatch.retry_policy`, `dispatch.semantic_review`, `dispatch.timings`, `dispatch.usage_limit`, `exit_codes`, `footprint_paths`, `infra`, `infra.command_metrics`, `infra.execution_deadline`, `infra.json_state`, `infra.local_process_env`, `infra.process_utils`, `installer`, `installer.contracts`, `integrator.failure_diagnostics`, `integrator.timeout_policy`, `labels`, `lock_contracts`, `merge_evidence`, `models`, `not_needed_review_contract`, `decision_explanation`, `operator_guidance`, `outcome_record`, `ownership_contracts`, `plan_identity`, `plan_writer`, `pr_freshness`, `remote_ci_checks`, `provisioning`, `recovery.contracts`, `recovery.plan_contracts`, `remediation`, `remediation.models`, `replan`, `replan.impact_models`, `replan.models`, `review.*`, `scratch`, `task_metadata`, `validation`, `version`, `workflow`, `workflow.contracts`, `routing`, `routing.contracts`, `local`, `local.contracts`, `local.models`, `read_dependencies.*` |

**Layer placement notes**:

- **Why DTOs sit at L0 below L1**: `GitHubForge` (L1) returns `IssueRecord` and `PrRecord`; placing DTOs above adapters would point that dependency upward.
- **Connector provisioning L2 modules (Envelope v2)**: The public wire uses `schema_version: 2` envelopes. `provisioning.connector_envelope` owns immutable types, strict JSON decoders (duplicate-key detection, no implicit coercion), and canonical digests; `provisioning.connector_validation` owns the shared validation entry point; `provisioning.connector_validation_flow` owns validated action selection, reconcile, and verify; and `provisioning.connector_plan` builds `draft_preview`, `preview`, and `approved_plan` envelopes. `connector_reconcile`, `connector_verify`, and `connector_parent_guard` drop legacy permissive decoders and delegate purely to the shared v2 validation path.
- **Definition of L4**: "Has a `main()` and nothing imports it except `cli`." `cli` is the sole exception because it dispatches to subcommand entrypoints (encoded in `ALLOWED_L4_DEPENDENTS`).
- **Representative cross-layer feature splits**:
  - `claim`: distributed lease contracts (L0 `claim.lease_contracts`), Git ref CAS lease, 3-layer footprint checks & eligible EPIC discovery (L2 `claim.remote_lease` / `claim.distributed_footprint` / `claim.epic_board`), claim selection/execution workflow (L3 `claim.service`), CLI (L4 `claim.cli`).
  - `dispatch` remote lock: schema v1 contracts (L0 `dispatch.remote_lock_contracts`), Git ref CAS acquire/expired-takeover/renew/release & session lifecycle (L2 `dispatch.remote_lock`), `--apply` / `--loop` integration and Fail-Closed exit code `2` (L3 `dispatch.loop` / L4 `dispatch.dispatcher`).
  - `review` / `complete`: Layer-1 review evidence schema (L0 `review.local_evidence`), local CLI review runner & `ci_evidence.json` v2 validation (L2 `complete.local_review_runner` / `complete.ci_evidence_models`).
  - `read_dependencies`: shared v1 contracts & pure rules (L0 `read_dependencies.*`), Git object/snapshot adapters (L1 `read_dependencies.git` / `storage`), flow integration (L2 `claim.read_checkpoint`, `complete.read_evidence`, `integrator.read_*`, `dispatch.semantic_review.read_context`).

#### Shared execution ledger

`ledger` is L2 shared infrastructure for `claim`, `complete`, `dispatch`, `integrator`, and status reporting, with a stricter rule: external dependencies inside `orchestune` are restricted to L0/L1 (Rule 6 in [§4.2](#42-invariants-enforced-by-ci)). Module responsibilities (`recovery_receipts`, `events_compaction`, `run_state_compaction`, etc.) and ownership contracts live in [ledger.md](architecture/ledger.md); `ActiveWorktree` lifecycle priority rules live in [state-recovery.md](architecture/state-recovery.md#active-worktree-lifecycle).

### 4.2 Invariants enforced by CI

`tests/test_architecture.py` checks all of the following on every run so the layer table cannot drift from code:

1. **Dependencies point downward.** No module imports a strictly higher layer; only `cli` may import L4 entrypoints.
2. **`git` and `gh` are confined to L1.** `subprocess` invocations naming either command are restricted to:

   | Command | Module allowed to run it |
   | --- | --- |
   | `gh` | `forge.admin` |
   | `git` | `infra.git_cli` |

   Agent CLI launches (`dispatch.targets`) and CI script execution (`dispatch.rebase`) are intentionally outside this guard; `uv` and `.venv` operations are encapsulated in L1 `infra.python_env`. The static AST check inspects literal argv lists to catch accidental L2 subprocess calls — treat any failure as a signal that the operation belongs in L1.
3. **No import cycles**, and no internal imports hidden inside function bodies (`cli` is the only exception for lazy startup).
4. **The table is exhaustive.** Every `.py` file under `orchestune/` (except `orchestune/__init__.py`, which declares the public boundary and is separately checked not to import L4) appears in exactly one layer in both English and Japanese docs.
5. **No cross-package import cycles (with allowlist ratchet)**: Circular imports between top-level packages (`orchestune.<pkg>`) are forbidden even within the same layer or downward. Pre-existing cycles are tracked in `KNOWN_PACKAGE_CYCLE_EDGES` with reasons and target issues; new cycles fail CI and resolved edges must be removed (ratchet). `orchestune/__init__.py` is exempt.
6. **Ledger imports only its own modules and L0/L1 dependencies.** `tests/test_ledger_architecture.py` rejects dependencies on other L2 or L3/L4 modules and preserves the absence of `ledger → claim/dispatch` and `complete → dispatch` edges.

### 4.3 Why `Forge` is a protocol, not a class

The L1 GitHub boundary is split into three `Protocol` classes rather than one concrete client:

- `IssueForge`: reading and labelling issues
- `PullRequestForge`: listing, creating, and merging pull requests
- `RepoAdminForge`: auth checks and label bootstrapping

`Forge` is their union, and `GitHubForge` is the single `gh`-backed implementation. Callers depend only on the slice they need (for example `run_bootstrap` takes only `RepoAdminForge`), preventing accidental cross-API calls and letting tests inject lightweight fakes such as `fake_forge` instead of patching module attributes.
