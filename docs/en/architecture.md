# Architecture & Design

This document explains how Orchestune builds conflict-free parallel tasks, drives agents autonomously, and integrates their changes safely.

## How to read this document

| If you want to know | Read |
| --- | --- |
| The overall flow | [1. System Overview](#1-system-overview) |
| Why the design is the way it is | [2. Core Design Principles](#2-core-design-principles) |
| How each subsystem works | [3. Major Subsystems Overview](#3-major-subsystems-overview) and the detail documents it links to |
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

Every read and write between the engine and GitHub goes through the L1 adapters (`forge` / `git_cli`); that containment is enforced mechanically by CI, as described in [§4.2](#42-invariants-enforced-by-ci).

The Integrator is triggered by a child Issue's `status:done` label rather than by a child PR. Its pre-merge CI runs in a temporary worktree of its own, separate from the agents' isolated worktrees; the engine never writes into an agent's workspace.

---

## 2. Core Design Principles

### 2.1 Design Goal: Quota Efficiency

Orchestune is an orchestrator for individual developers and small teams. The AI usage quota (a subscription's session/weekly allowance) is fixed, and so are the hours a human can be at the desk.

Every design decision below follows from a single optimization target: **maximize the finished, mergeable work produced per unit of quota consumed**. Minimizing wall-clock time on any individual task is **not** the goal. For a small task, prompting one agent directly is both faster and cheaper than decomposition, provisioning, and dispatch.

Three consequences run through the rest of this document:

* **Rework is the main waste.** A merge conflict, a wrongly scoped subtask, or a duplicated implementation costs quota twice. The conflict-prevention analysis and the shared-contract gate trade a small up-front planning cost for avoided rework, and pre-merge CI catches mechanical breakage before it propagates downstream.
* **Parallelism is the mechanism, not the goal.** Independent subtasks let several agents burn quota at once instead of one agent burning it in sequence, so DAG construction exists to find as much *safe* parallelism as the task allows.
* **Unattended operation is what converts parallelism into quota efficiency.** The gains only materialize if runs can proceed while the human is away (overnight, or in a stateless CI runner). That is why state is self-healing from GitHub, why child-level integration merges without a human, and why human judgment is confined to two gates. A design that required a click per subtask would stall the pipeline on human availability.

<a id="determinism"></a>

### 2.2 Determinism: the LLM judges, Python owns the automated shared-state transitions

An LLM call is a scarce operation that consumes quota. Orchestune therefore **spends LLM calls only where judgment cannot be replaced (decomposition, implementation, semantic review of an integration diff, and the `status:not-needed` assessment) and handles everything else in deterministic Python**. Polling labels, recomputing the DAG, rebuilding local state, garbage collection, and escalation could all be delegated to an agent, but each delegation is paid for in quota.

This pays twice: every deterministic step is quota not spent directly, and it also removes the rework that non-deterministic behaviour produces (the main waste named in §2.1).

The dividing line is not "what the LLM does not do" but **scope**: whose territory is being written to.

| | Writes to |
|---|---|
| **LLM** | The isolation it was given (its worktree and its own branch), plus the statement of its judgement (Outcome Records, comments, a PR; or verifier verdict labels in the independent not-needed review routine) |
| **Python** | **The shared state that advances automatically** (integration merges from a child PR into the parent branch, whether an Issue lives or dies, routine label transitions, dependency resolution, the quota ledger) |
| **Human** | **The acceptance merge** (the final PR from the parent branch into `main`; the "one human click") |

Worker implementation agents never mutate shared GitHub labels directly. When an implementation agent finds a requirement already satisfied, it records an Outcome Record (`<!-- orchestune:outcome -->` with `result: not-needed`) as a comment rather than modifying labels. It commits, pushes, and opens PRs only within its assigned branch.

The only exception is the dedicated independent verification reviewer session in Cloud Routine, which attaches verdict labels as instructed by `integration_coordinator`. **What the agent never decides is whether that work enters shared state.**

#### Premise: both the LLM and the infrastructure will be wrong

Determinism alone is not enough. Because both LLM output and infrastructure can fail, Orchestune **enumerates the deviation points individually and gives each one a deterministic detection and recovery path**.

| Deviation | Detection | Deterministic handling |
|---|---|---|
| Bad decomposition (an unestablished shared extension point) | [Shared-contract gate (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#5-ordinary-footprint-overlap-vs-the-shared-contract-gate) | Warning |
| Stale plan (a declared `symbol` does not exist) | [AST symbol verification (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#6-reconciling-the-decomposition-plan-against-the-codebase-staleness-detection) | Neutral note in the Issue body |
| Bad declaration (a change outside the footprint) | Runtime deviation detection (`dispatch.locks.check_footprint_deviation`) | Conflict Graph recomputation (with exclusion rules and a retry cap) |
| Infrastructure failure (local state lost) | — | [Rebuild from GitHub as the source of truth (state-recovery.md)](architecture/state-recovery.md#2-github-as-the-source-of-truth) |
| The agent's own report (`result: not-needed`) | Re-verification by an independent session that carries no memory of it (Cloud Routine target only) | Deterministic close from Python, driven by the outcome record and status label |

And **loops are bounded, with a terminal state**, though not on every path today.

- Bounded by default: runtime Conflict Graph recomputation retries, concurrent executions (`max-concurrent`), and requeues from a zombie/timeout reclaim (`--max-task-reclaims`, 3 by default).
- Task timeouts: **on by default** (`task-timeout-seconds = 7200`, with external executions held until their stop is confirmed).
- The Integrator's own waits: dependency preparation, CI and each parent Issue's cycle have deadlines. A confirmed timeout is retried at most `max-integration-timeout-retries` times from a GitHub-held count, and an unconfirmed stop, rollback or write is held for a human ([Integration §5](architecture/integration.md#bounded-execution)).
- The time-based launch cap (`max-launches-per-window`) and token caps: **off by default**, and must be set explicitly if you need them (see the [Usage & Command Reference](usage.md)).

When automation cannot converge, the Issue moves to `status:blocked-human-review` and stops.

`tests/test_architecture.py` mechanically checks the finite retry/reclaim/review-timeout settings against their declared terminal behaviour. The check deliberately uses an explicit registry: it rejects new settings that match this recovery-loop naming contract without a terminal mapping, while leaving unrelated bounded controls to their feature-specific tests.

> **Known gaps**: one path currently never reaches a terminal state.
> - **Token usage is not observable.** `max_tokens_per_window` never fires on the cloud dispatch targets (`ClaudeCodeCloudRoutineDispatchTarget`, `CodexCloudDispatchTarget`): the default `collect_usage` returns `None` and neither target overrides it. No polling API is published for a cloud session's consumption, and even `is_complete` falls back to PR creation as a proxy signal. So **the token cap is inert on the primary unattended path**.
>
>   This is upstream of persistence (the data is never produced in the first place) and is revisited when such an API becomes available. `recompute_count`/`forced_serial` (child Issue body) and `launch_history` (parent Issue body) are persisted and outside this gap.

What Orchestune **aims for** is not that everything resolves automatically, but that **it either converges or halts in a state a human can act on**. As above, that is a design goal rather than a property every path already satisfies.

<a id="human-approval-points"></a>

### 2.3 Human Approval Points

Orchestune is designed so a human makes a decision at exactly two points in the lifecycle; everything between them runs autonomously.

1. **Decomposition Gate**: Before dispatch begins, a human reviews and approves `decomposition_plan.md` (subtask boundaries, footprints, dependencies).
2. **Acceptance Gate**: The final PR from `parent/issue-{N}` into `main` is the one merge a human must perform. Once it's merged, Orchestune closes the parent Issue automatically. No separate manual close step is needed.

Between these two gates, child-level integration PRs, CI verification, and the resulting Issue closes all proceed without per-task human approval. The one automated stop is the child review-evidence gate described below: it halts the parent-branch update and hands the decision to a human only when a child lacks passing review evidence. `risk:flagged` labels surface sensitive subtasks for visibility, but are informational only; they do not add a third blocking gate.

#### Why two gates are enough

Every subtask's history (Issue, PR, commits, CI logs) is preserved on GitHub, so human review effort doesn't need to happen inline with every child merge. It can be scoped up front (decomposition) and reconciled at the very end (the single acceptance merge) without losing traceability.

#### CI as the de facto quality gate

The pre-merge CI verification described in the integration pipeline substitutes for per-task human review. Every child integration PR must pass CI before the integrator merges it into `parent/issue-{N}`, so mechanical correctness is enforced automatically even though no human looks at each individual diff.

#### Two-tier review gate (Layer 1 child review-evidence + Layer 2 integration semantic review)

CI is not the only automated gate. Orchestune provides a two-tier safety gate: child PR review evidence (Layer 1) and integration-PR semantic review (Layer 2).

- The development skill (layer 1): runs the review loop on the child PR, and the LLM records a judgment for every finding.
- `orchestune complete --apply --result done`: verifies that judgment table together with the PR's freshly acquired review state and reviewed SHA, and saves the outcome as review evidence in the done Outcome Record. It rejects the completion and posts nothing when verification fails.
- Integrator & Runner (layer 2): for multi-task integration PRs, the post-cycle `SemanticReviewCycleRunner` advances the semantic review and fix loop (default `required`), while the Integrator finalizes it. Single-child integrations bypass Layer 2 via the single-task Fast-Path. For local CLI targets (`claude-cli`, `codex-cli`, `agy-cli`, `grok-cli`), fix agents run in a dedicated detached worktree managed by `dispatch.local_semantic_fix` rather than the primary checkout, and the worktree is cleaned up upon operation termination.

Under the default `required` setting, a child without passing evidence for the exact commit being merged stops the integration (fail-closed) and the parent Issue moves to `status:blocked-human-review`. Details: [integration.md](architecture/integration.md); operation, resume and migration: [Usage §4.5](usage.md#45-child-review-evidence-gate-and-layer-2-semantic-review-gate).

#### Traceability backstop

`orchestune-dispatch`'s event log (`events.jsonl`) does not survive between CI runs, so it cannot serve as durable history on its own. Each applied dispatch cycle therefore posts a cycle report as a comment to the parent Issue when it ends. When it posts, what it contains, how failures are handled, and the `timings` in cycle records are described in [Dispatch Cycle Reports & Timings (dispatch-cycle.md)](architecture/dispatch-cycle.md).

This keeps human review effort concentrated where judgment matters most (scoping and the final acceptance merge), while everything mechanical in between, including Issue closing at both tiers, is fully automated.

---

## 3. Major Subsystems Overview

Detailed specifications, mathematical models, and control flows are modularized into the following dedicated subdocuments:

### 3.1 DAG Construction, Scheduling & Conflict Prevention
Details: [DAG Construction, Scheduling & Conflict Prevention (dag-and-scheduling.md)](architecture/dag-and-scheduling.md)

* **Dual-Graph Model**: Decouples causal dependencies (`depends_on`) in the **Precedence DAG** from symmetric mutual exclusions (`footprint`/`symbols`/`shared_contract` overlaps) in the **Conflict Graph**.
* **Similarity & Conflict Analysis**: IDF-weighted Otsuka-Ochiai similarity metric for overlap calculation (adapted from the Co-Coder paper).
* **Scheduling Algorithm (#660)**: Multi-factor greedy scoring based on Precedence DAG critical path (bottom level), successor release count, historical cost and rework risk estimates, token window budgets, and aging for starvation freedom.
* **Execution Profiles & Model Resolution (#670)**: Abstract execution profiles (`deep-reasoning`, `fast-code`, etc.) mapped deterministically to target-specific LLM models and reasoning tiers (`resolve_execution_profile` / `ExecutionSelection`). The #660 scheduler decides "WHEN and WHICH tasks to launch" and Execution Profiles decide "HOW selected tasks execute", keeping the two responsibilities clearly separate.
* **Shared-Contract Gates & AST Symbol Verification**: Proactive hotspot detection for unestablished shared extension points and non-blocking staleness detection between plans and codebases.

### 3.2 Stateless CI & Self-Healing State Recovery
Details: [Stateless CI & Self-Healing State Recovery (state-recovery.md)](architecture/state-recovery.md)

* **Stateless Execution Model**: Designed for ephemeral CI environments (such as GitHub Actions) where state is reconstructed directly from GitHub issue labels and PR branches.
* **GitHub as Single Source of Truth**: Rebuilding active and queued states from GitHub `status:*` labels and protecting zombie/timeout recovery with terminal caps (`task_reclaim_counts`, #512).
* **Repository Consistency Control Loop**: `ConsistencySupervisor` is the single owner of repair decisions, ordering, bounded retries, authoritative re-observation, and aggregated outcomes. Typed executors keep Forge, Git, process, worktree, and `run_state.json` mutations behind live preconditions. The off/shadow/repair setting stages only the additional repository-wide loop; the established safe status, recovery, and GC self-healing boundaries remain enabled by default. See [Stateless CI & Self-Healing State Recovery](architecture/state-recovery.md#3-repository-consistency-control-loop).

### 3.3 Integration Pipeline, Two-Tier Branch Model & Auto-Rebase
Details: [Integration Pipeline, Two-Tier Branch Model & Auto-Rebase (integration.md)](architecture/integration.md)

* **Two-Tier Branch Model**: Long-lived `parent/issue-{N}` branches isolate child merges; child PRs are verified with pre-merge CI and merged/closed automatically.
* **Auto-Rebase (stacking)**: the dispatcher rebases a downstream in-flight branch only when the [shared stack-target policy](architecture/integration.md#dependency-target-fallback) returns **the branch of a single dependency that has passed CI but is not yet effectively complete**.
  * With no target it skips the rebase and launch falls back to `parent/issue-{N}` (or `origin/main` without a parent Issue).
  * When a target does exist, the launch base is that dependency branch instead, so whether work already merged into `parent/issue-{N}` comes along depends on that branch.
* **Acceptance Gate**: Final PR from `parent/issue-{N}` to `main` reviewed and merged by a human (the only human click).
* **Concurrency Control**: Same-machine file lock assumptions (#377), recommended `concurrency` group configurations for GitHub Actions, and CAS defense-in-depth (#435).

<a id="dependency-cycle-context"></a>

### 3.4 CycleContext Session / Unit of Work and the single dependency-state port

`CycleContext` is the public Session / Unit of Work for one dispatch cycle. It
owns initial observations and confirmed in-cycle deltas, while durable GitHub and
`RunState` data remain outside the context. `CycleQueries` exposes immutable
`CycleTask` metadata and semantic dependency/state queries; raw dependency
declarations are supplied to DAG consumers only as derived `SubTask` inputs.
The L2 `CycleTaskView` owns the query implementations and shares its mutable
cycle ledger with `_CycleState`, which remains the query and record port.
`CycleActions` owns the cycle's `RunState` and is bound to the context once, so
every phase observes and records through the same boundary.

The record APIs perform no external I/O and accept only facts confirmed by a
successful caller action. `record_transition` validates the issue, target status,
and execution claim before it accepts a retry or applies transition rules. A
confirmed completion may receive its terminal label later, but stale nonterminal
updates and active execution after completion are rejected. Launch facts require a
positive non-bool PID or a nonempty external ID; invalid handles and times are
normalized to `None`, and an indeterminate launch is not exposed as definite.

Callers re-query after `record_*` to observe a change. The dispatcher introduces
neither a public `DispatchSnapshot` nor a cycle freeze point, distributed
transaction, or automatic rollback.

The dependency contracts are defined in these detail documents:

- [Identity / Lifecycle / Policy and the stack contract](architecture/dag-and-scheduling.md#dependency-three-layers)
- [Successful postconditions for record APIs](architecture/state-recovery.md#dependency-record-postconditions)
- [Shared target policy and fallback](architecture/integration.md#dependency-target-fallback)

### 3.5 Dispatch Cycle Reports & Timings
Details: [Dispatch Cycle Reports & Timings (dispatch-cycle.md)](architecture/dispatch-cycle.md)

* **Cycle report**: at the end of each applied dispatch cycle, a summary of selected tasks, deviations, completions, and promotions is posted as a comment to the parent Issue (#396).
* **Timings**: cycle records carry per-phase durations and the number of `gh` attempts.

---

## 4. Module Layers & Package Boundary

`orchestune/__init__.py` declares the package's public API in `__all__`. Anything
not listed there is internal: it exists to serve the layers below and may be
renamed or removed without a deprecation cycle.

### 4.1 The five layers

The advisory final acceptance component `integrator.final_acceptance_review` belongs to L2 under the table's `integrator.*` rule; `integrator.parent_completion` calls it from L3.

Every module in `orchestune/` belongs to exactly one layer. A module may import
from its own layer or from any layer below it, never from a layer above.

In the table, `pkg.*` stands for every module of the top-level package `pkg` that is not listed by name elsewhere in the table (the package's `__init__` and its subpackages included), and `name` stands for that one module (a bare package name is its `__init__`). Each `pkg.*` sits in the row of the layer most of the package's modules belong to; modules of another layer are listed individually in their own row. The feature packages (`claim`, `complete`, `dispatch`, ...) are split across layers on purpose: each bundles one feature's CLI (L4), workflow (L3), logic (L2) and data types (L0). `review.local_evidence` lives in L0 under `review.*` and defines the shared head-bound evidence schema, digest verification, and `review.judgment` conversion for local-CLI and subagent Layer-1 reviews. `complete.local_review_runner` is L2 under `complete.*`: it launches a local CLI or records a subagent review, and it reads Git only through `infra.git_cli`. `complete.ci_evidence_models` lives in L2 under `complete.*` and defines the `ci_evidence.json` v2 schema models, exceptions, and raw JSON validation.

Read evidence connects the claim-start checkpoint, the frozen Outcome submitted with `complete --read-evidence`, and the integrated-reader snapshot so recorded reads can be checked in both directions before parent integration. `read_dependencies.contracts` owns the shared v1 types and pure decision rules; `codec`, `detection`, `validation`, `report_codec`, and `snapshot_codec` are L0. `read_dependencies.git` and `storage` are L1 adapters for Git objects and snapshots. `claim.read_checkpoint`, `complete.read_evidence`, `integrator.read_context`, `read_gate`, `read_reports`, `read_publish`, and `dispatch.semantic_review.read_context` connect the contract to the existing claim, completion, Layer-2 review, and integration flows.

The Integrator checks new readers against prior changes (forward), readers and writers within one attempt, and integrated readers against incoming changes (reverse). A path/content intersection produces `candidate_stale`; it does not assert a semantic defect. Candidates and a report digest go through the existing Layer-2 review, and a changed head or report requires revalidation. Missing evidence and partial coverage remain `unknown`. `stale-read-gate` defaults to `advisory` (report only); `off` skips detection; `required` blocks the parent update until coverage and required Layer-2 validation are complete. The guarantee covers recorded dependencies on Git-tracked files, not unobserved reads or semantic correctness. [Closed Issue #490](https://github.com/Saltmu/orchestune/issues/490) is background design material only; this feature does not provide tool-call telemetry or a serializability guarantee.


| Layer | Role | Modules |
| --- | --- | --- |
| **L4** | **Entrypoints**<br/>the modules that expose a `main()` | `blocked_cli`, `bootstrap`, `claim.cli`, `cli`, `complete.cli`, `config_wizard.cli`, `context.cli`, `dag.cli`, `dispatch.dispatcher`, `dispatch.doctor.cli`, `dispatch.gc_cli`, `dispatch.review_cli`, `dispatch.reviewer_cli`, `installer.cli`, `maintenance.cli`, `monitor`, `provisioning.cli`, `recovery.cli`, `remediation.cli`, `replan.cli`, `scratch.cli`, `workflow.cli`, `local_trial.cli` |
| **L3** | **Workflows**<br/>dispatch cycle and integration pipelines | `claim.amend`, `claim.service`, `complete.service`, `complete.unclaimed`, `config_wizard.tui`, `config_wizard.wizard`, `dispatch.cycle.run`, `dispatch.cycle.actions`, `dispatch.cycle.context`, `dispatch.cycle.execution`, `dispatch.cycle.execution_contracts`, `dispatch.cycle.report`, `dispatch.cycle.state_changes`, `dispatch.gc_service`, `dispatch.phase.gc`, `dispatch.phase.rebase`, `dispatch.phase.reconciliation`, `dispatch.phase.scheduling`, `dispatch.loop`, `dispatch.postcycle`, `dispatch.pre_scheduling_integration`, `dispatch.reporting.report`, `installer.doctor`, `installer.engine`, `installer.migration`, `integrator`, `integrator.child_issue_close`, `integrator.coordinator`, `integrator.parent_completion`, `integrator.review_gate`, `integrator.steps`, `integrator.types`, `maintenance`, `maintenance.prune`, `provisioning.flow`, `recovery.abandoned_in_progress`, `recovery.blocked_restart`, `recovery.external_service`, `recovery.service`, `remediation.apply`, `replan.apply`, `local_trial.service` |
| **L2** | **Domain**<br/>DAG construction, scoring, dispatch mechanics | `claim.*`, `complete.*`, `config_wizard.*`, `tui.*`, `config_schema`, `execution_profiles`, `consistency.*`, `context.compose`, `dag.*`, `dependencies.*`, `dispatch.*`, `installer.*`, `integrator.*`, `issue_notice`, `issue_parsing`, `ledger.*`, `pr_link_notice`, `pr_link_notice_trust`, `provisioning.*`, `recovery`, `recovery.external_completion`, `recovery.external_execution`, `recovery.release_review`, `remediation.*`, `replan.*`, `session_dirs`, `setup_skills`, `parent_status`, `status_snapshot`, `targets.*`, `task_branch_resolution`, `worktree_ops.*`, `workflow.stages`, `workflow.check`, `workflow.next`, `workflow.readers`, `workflow.guidance`, `local_trial.*` |
| **L1** | **Adapters**<br/>the modules that run external developer tools | `forge.*`, `infra.*`, `read_dependencies.git`, `read_dependencies.storage`, `context.fetch`, `context.storage` |
| **L0** | **Infra**<br/>pure DTOs and dependency-free helpers | `blocked_report`, `bounded_limit`, `branch_naming`, `claim`, `claim.contracts`, `claim.lease_contracts`, `complete`, `complete.contracts`, `config_contracts`, `consistency.contracts`, `consistency.models`, `consistency.vocabulary`, `context.*`, `dag`, `dag.models`, `dispatch`, `dispatch.config`, `dispatch.cycle`, `dispatch.cycle.events`, `dispatch.doctor`, `dispatch.doctor.models`, `dispatch.launch`, `dispatch.phase`, `dispatch.recovery`, `dispatch.reporting`, `dispatch.reporting.progress`, `dispatch.result`, `dispatch.retry_policy`, `dispatch.semantic_review`, `dispatch.timings`, `dispatch.usage_limit`, `exit_codes`, `footprint_paths`, `infra`, `infra.command_metrics`, `infra.execution_deadline`, `infra.json_state`, `infra.process_utils`, `installer`, `installer.contracts`, `integrator.timeout_policy`, `labels`, `lock_contracts`, `merge_evidence`, `models`, `not_needed_review_contract`, `operator_guidance`, `outcome_record`, `ownership_contracts`, `plan_identity`, `plan_writer`, `pr_freshness`, `provisioning`, `recovery.contracts`, `remediation`, `remediation.models`, `replan`, `replan.models`, `review.*`, `scratch`, `task_metadata`, `validation`, `version`, `workflow`, `workflow.contracts`, `local_trial`, `local_trial.contracts`, `local_trial.models`, `read_dependencies.*` |

(Note: For Push/Pull hybrid operation, distributed lease contracts live in L0 `claim.lease_contracts`, Git ref CAS lease operations and 3-layer distributed Footprint checks live in L2 `claim.remote_lease` / `claim.distributed_footprint` under `claim.*`, and `claim --next` orchestration lives in L3 `claim.service` / L4 `claim.cli`.)

Pure data-transfer modules (`models`, `dag.models`, `dispatch.result`) sit at
**L0**, below the adapters, because `GitHubForge` returns `IssueRecord` and
`PrRecord`. Putting the DTOs above the adapter that produces them would make
that dependency point upward.

L4 is defined by "has a `main()`, and nothing but `cli` imports it", not by
"contains only argparse wiring". `cli` is the exception because it dispatches to
the other five; the guard encodes that as `ALLOWED_L4_DEPENDENTS`.

New code belongs in the layer that owns the behaviour, and this section and `tests/test_architecture.py` keep enforcing it mechanically.

#### Shared execution ledger

`ledger` is L2 shared infrastructure for `claim`, `complete`, `dispatch`,
`integrator`, and status reporting. Its dependency rule is stricter than the
general layer rule: ledger may import its own modules, but its other dependencies
inside `orchestune` must be L0/L1 (rule 6 in §4.2). Ledger does not depend on
claim or dispatch.

The responsibilities of each ledger module, the ownership contracts, and the
boundaries of `targets`, repository configuration, and the consistency status
kernel are described in [Shared Execution Ledger & Package Boundaries (ledger.md)](architecture/ledger.md).
`ledger.recovery_receipts` owns the typed operation-specific recovery receipt
records and their JSON codec, and `ledger.events_compaction` handles single-owner-locked
atomic compaction, archiving, and `intent_id` checkpoint preservation for `events.jsonl`.
`ledger.run_state_compaction` provides fail-closed archiving and compaction of completed history in `run_state.json`. Above L2, L3 `maintenance` / `maintenance.prune` handle guarded pruning of old reports, `.orchestune/tmp/`, and completed logs, while L4 `maintenance.cli` exposes the `orchestune maintenance compact` and `prune` entrypoints.
For detailed `ActiveWorktree` specifications and lifecycle priority rules, see
[Stateless CI & Self-Healing State Recovery (state-recovery.md)](architecture/state-recovery.md#active-worktree-lifecycle).

### 4.2 Invariants enforced by CI

`tests/test_architecture.py` checks all of the following on every run, so the
table above cannot silently drift from the code:

1. **Dependencies point downward.** No module imports a module in a strictly
   higher layer. In particular nothing imports an L4 entrypoint except `cli`,
   which composes them.
2. **`git` and `gh` are confined to L1.** `subprocess` invocations naming
   either command are partitioned exactly as follows; no other module may
   grow one.

   | Command | Module allowed to run it |
   | --- | --- |
   | `gh` | `forge.admin` |
   | `git` | `infra.git_cli` |

   Target is VCS and GitHub client surface only. Other external process launches
   are deliberately outside it and are not guarded: `dispatch.targets` launches
   the agent CLIs and `dispatch.rebase` shell out to CI scripts. uv
   dependency synchronization and repository-local `.venv` virtualenv operations
   are encapsulated by the L1 `infra.python_env` adapter.

   Scope of the check: the guard reads the command out of the source, so it sees a literal list, passed inline or through a variable that some assignment in scope binds to one. It models Python's scoping rules well enough to be trusted on ordinary code: it follows branches and loops, keeps class bodies out of their methods, honours `global`/`nonlocal`, and reads the `args=` keyword as well as the first positional argument.

   It does not evaluate anything, however. A command assembled at runtime, read from configuration, or handed in by another module escapes it entirely.

   That boundary is deliberate. This invariant exists to catch the accident (someone reaching for `subprocess` in an L2 module instead of `run_git`), not to prevent a determined bypass. Anyone who wants to run `git` outside `git_cli` can do so, and no static check in a test file will stop them; the thing standing in their way is code review. So write `git`/`gh` argv as a literal, and treat a failure here as "this belongs in L1", not as a puzzle to route around.

3. **No import cycles**, and no internal import hidden inside a function body
   (which would evade the cycle check). `cli` is exempt from the second rule
   because it defers entrypoint imports to keep startup fast.
4. **The table is exhaustive.** Every `.py` file under `orchestune/` appears in
   exactly one layer, in both the English and Japanese documents, with one
   deliberate exception: `orchestune/__init__.py` itself. The package root
   *declares* the boundary rather than living inside it, so it has no layer and
   is not subject to rule 1. What it may import is checked separately: a
   dedicated test asserts it pulls in no L4 entrypoint, which is the property
   that would otherwise be lost.
5. **No cross-package import cycles (with allowlist ratchet)**:
   In addition to module-level cycle prohibition (Rule 3), circular imports between top-level packages (`orchestune.<pkg>`, or the module name for standalone modules) are forbidden. Cross-package cycles are not allowed even within the same layer or in downward-pointing directions.
   - Pre-existing cycles are explicitly tracked in `KNOWN_PACKAGE_CYCLE_EDGES` with stated reasons and planned resolution issues, and verified via strongly connected components (SCC) over the reduced package graph.
   - Introducing new unauthorized cycles fails CI, and resolved cycle edges must be removed from the allowlist (ratchet).
   - The package root (`orchestune/__init__.py`), which declares public re-exports (Rule 4), is exempt from cross-package cycle tracking.
6. **Ledger imports only its own modules and L0/L1 dependencies.** The dedicated
   test rejects dependencies on other L2 modules as well as L3/L4 modules, which
   the general downward-layer rule alone cannot ensure. Synthetic graphs in
   `tests/test_ledger_architecture.py` exercise the same guard for package
   initializers and nested modules, both allowed and forbidden dependencies.
   Ownership contracts remain dependency-free; companion tests preserve the
   absence of ledger → claim/dispatch and complete → dispatch edges.

### 4.3 Why `Forge` is a protocol, not a class

The L1 boundary is expressed as three `Protocol` classes rather than one
concrete client, so callers depend only on the slice of GitHub they actually
use:

- `IssueForge`: reading and labelling issues
- `PullRequestForge`: listing, creating and merging pull requests
- `RepoAdminForge`: auth checks and label bootstrapping

`Forge` is their union, and `GitHubForge` is the single `gh`-backed
implementation. A caller that only needs to bootstrap labels (`run_bootstrap`)
takes a `RepoAdminForge`, so it cannot reach for PR APIs by accident and its
tests need a double with two methods rather than twenty.

Because the abstraction is a protocol, a test can inject a fake instead of
patching module attributes: `IntegratorConfig(forge=...)` and
`DispatcherConfig(forge=...)` accept any object satisfying it, and the shared
`fake_forge` fixture supplies one.
