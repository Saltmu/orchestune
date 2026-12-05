# DAG Construction, Scheduling & Conflict Prevention

This document provides detailed specifications for Orchestune's dual-graph model (Precedence DAG and Conflict Graph), similarity-based conflict prevention, critical-path scheduling algorithm, abstract Execution Profiles for model resolution, shared-contract gates, and AST symbol verification. For the high-level system overview and core design principles, see [Architecture & Design](../architecture.md).

---

## 1. Dual-Graph Model (Precedence DAG & Conflict Graph)

Orchestune analyzes subtask relationships as two independent models. `depends_on` is a causal relationship—its predecessor must complete first—and belongs to the **Precedence DAG**. Overlap in `footprint`, `symbols`, or shared-contract metadata is a symmetric “must not run together” relationship and belongs to the **Conflict Graph**.

```mermaid
graph TD
    A[Decomposition Plan] --> B[Static Code Analysis]
    B --> C[Compute Similarity Metrics]
    C --> D[Identify File/Symbol Overlaps]
    A --> E[Construct Precedence DAG from depends_on]
    D --> F[Construct Symmetric Conflict Graph]
    E --> G[Cycle & Topological Check]
    F --> H[Conflict-aware Scheduling]
    G --> H
```

> **Reference**: the similarity-based task partitioning in this section derives from the Co-Coder paper (Xu Yang, Lunyiu Nie, Ethan Chandra, Stanislav Gannutin, Fangru Lin, Swarat Chaudhuri. "When Parallelism Pays Off: Cohesion-Aware Task Partitioning for Multi-Agent Coding." arXiv:2606.00953, 2026).
>
> That paper builds a symbol-sharing graph from a repository's static interface and runs Infomap community detection to assign files to agents, optimizing for critical-path length plus communication cost.
>
> Orchestune adapts this for an operational tool: the objective changes from cohesion/cost optimization to conflict avoidance, the graph's source changes from existing repository files to a decomposition plan's declared `footprint`/`symbols`, and it uses IDF-weighted Otsuka-Ochiai similarity. See the docstring in `orchestune/dag/similarity.py` for details.

---

## 2. Conflict Prevention Mechanism

* **Overlap Analysis**:
  When multiple tasks attempt to edit the same files or symbols, merge conflicts are likely. Orchestune computes similarity metrics and stores the result as a symmetric `ConflictEdge`, including its score, reason, and resources. Priority and task IDs never turn that exclusion into an arbitrary directed dependency.
* **Safe Parallelization**:
  The dispatcher obtains the dependency-ready set from the Precedence DAG, then uses a deterministic priority-ordered greedy selection. A candidate is selected only when it is not adjacent in the Conflict Graph to an active task or a task already selected in the same cycle. A conflict-only task can therefore be reconsidered after its neighbor finishes, without receiving a permanent artificial order.

Cycle detection and topological sorting inspect only the Precedence DAG. The undirected Conflict Graph has no cycle error, and conflict information is never discarded when the same pair also has an explicit dependency. `orchestune-dag --json` exposes `precedence_edges` and `conflict_edges` separately; the backward-compatible `edges` key now aliases precedence edges only.

---

## 3. Scheduling: Critical Path and Resource Constraints

Which member of the ready set to launch is treated as maximizing "finished, mergeable work per unit of AI quota" rather than as minimizing wall-clock time (#660). The dispatcher scores every candidate and selects greedily in descending order (ties broken by ascending issue number).

```text
score = base priority
      + aging
      + critical path bonus
      + successor release bonus
      + partial progress bonus
      - estimated token penalty
      - rework risk penalty
```

* **Critical path / successor release bonus**: the **bottom level** derived from the Precedence DAG (a task's own estimated duration plus the longest chain of successors) and the number of reachable successors, each normalized to `[0, 1]` across the candidate set (`orchestune/dispatch/critical_path.py`). A safe, observable degradation beats carrying exact reachability machinery for metadata that should never have been corrupt.
  * **Complexity and exactness**: Bottom levels and direct successor counts walk every edge once, so they are computed in `O(V + E)` and are exact for any acyclic graph, regardless of size.
  * **Large-graph degradation**: Reachable successor counts are a transitive closure and therefore `O(V * E)` in the worst case, so above `MAX_TRANSITIVE_CLOSURE_NODES` (512) nodes the closure is abandoned and degrades deterministically to direct successor counts.
  * **Cyclic degradation**: Hand-edited `depends_on` cycles never raise, but no reverse topological order exists for them, so a single pass understates the ranks. On a cycle, bottom levels are therefore neutralized to zero, reachable successor counts fall back to direct successors, and both the critical-path and successor-release bonuses are disabled so inexact values cannot reorder candidates.
  * **Observing degradation**: `PrecedenceRanks.exact_bottom_level` and `exact_downstream` distinguish this cyclic fallback from a large acyclic graph, where the bottom level remains exact and the direct-successor fallback remains useful.
* **Cost estimates**: duration, token consumption, and rework risk are estimated from the medians of the completion history the dispatcher already keeps for KPI aggregation (`RunState.completed_worktrees`, see `orchestune/dispatch/cost_model.py`).
  * **Fallback order**: The estimate degrades in three steps: the task's own history, then fleet-wide history, then a deterministic default.
  * **Unknown token handling**: Tokens alone stay `None` when unknown — estimating 0 would make the task look free, and inventing a default would drive the quota check from a number with no evidence behind it.
  * **Rework risk**: Maps "attempted `n` times and still queued" to `n / (n + 1)`: monotonic, but never reaching 1.
* **Relationship to priority**: the critical-path and successor-release bonuses plus the token and rework penalties sum (`QUALITY_SPAN`) to less than the smallest gap between adjacent priority levels (`MIN_PRIORITY_GAP` = `1.0`). Bounding all four terms means a task's position on the critical path never overrides a `priority:*` label when waits are equal; it decides between tasks of equal priority.
  * **Mechanical verification**: The invariant is checked mechanically in `tests/test_dispatch_scheduling.py`.
  * **Exception**: The partial-progress bonus (`1.0`) is deliberately outside this bound — resuming interrupted work has outranked one priority step since before #660.

> [!NOTE]
> **Why bound the sum of all four terms (`QUALITY_SPAN`) (PR#665 review)**: What has to be bounded is the spread **between** two candidates, not the bonuses one candidate can collect. A lower-priority task can take the full bonus at the same time as a higher-priority one takes the full penalty, so capping only the bonus side still leaves `bonus + penalty` of room to invert a priority step.

### Resource Constraints

**Active ledger integrity**: An active ledger entry must carry the current ownership, identity, and lifecycle fields. Only an optional token estimate may fall back to the current estimate; a missing or invalid required field rejects the ledger rather than treating active work as empty.

| Gate | Role | Default | Exemption / Degradation | Skip Reason |
| :--- | :--- | :--- | :--- | :--- |
| `max-concurrent` | Primary concurrency ceiling enforced by `quota_available` | Configured value | None | `quota-exhausted` |
| `max-launches-per-window` | Launch cap per `window-seconds` (default 7200) | Unset (no cap) | `0` prohibits launches; positive value caps launches per window | `quota-exhausted` |
| `--max-tokens-per-window` | Skips candidates whose estimated token cost exceeds remaining window budget (ceiling enforced by `quota_available`'s hard gate) | Unset (no cap) | First selection of a batch is exempt only when no reservation stands; unknown token cost (`None`) is excluded from budget filtering | `token-budget` |
| Conflict Graph | Excludes combinations that cannot run concurrently from the same batch | Always active | None (applied independently of causal dependencies) | `conflict` |

**Token reservation & first-item exemption rules**:
* **First-item exemption**: When `--max-tokens-per-window` is set, the first selection of a batch is exempt from budget filtering when no reservation stands — otherwise a queue whose only candidates each estimate above the remaining budget would never progress (a path with no terminal).
* **In-flight reservations**: Because `remaining_token_budget` counts only the measured usage of *completed* worktrees (the pre-existing #438 semantics), the estimated cost of still-running launches is additionally reserved against the budget.
* **Fixed reservation amount**: Each reservation is captured in `ActiveWorktree` at launch time, so a later completion cannot move the fleet median and retroactively shrink an in-flight reservation.
* **Safe degradation when unknown**: Candidates whose token cost is unknown (`None`) are excluded from budget filtering rather than guessed at, and a candidate stopped by the window ceiling is reported as `token-budget`, not the generic `quota-exhausted`.

> [!NOTE]
> **No exemption while a reservation stands (PR#665 review)**: The first-item exemption is withheld while any in-flight reservation stands. Minting a fresh exemption per invocation would let a re-run inside the same window project past the ceiling. When something is already in flight, its completion is what guarantees progress, so no exemption is needed.

### Starvation Freedom
The aging term measures how many launch windows separate a candidate's wait from the shortest wait in the candidate set, and is unbounded. Every other component spans a finite range (`BOUNDED_SCORE_SPAN`), so as long as resources keep being supplied, a continuously eligible task eventually outscores every other candidate. That is the terminal guarantee against "critical-path-first starves low-rank tasks".

### Observability
Every candidate — selected or not — has its decision rationale and actual launch outcome recorded transparently.

* **Destinations and recorded fields**: Every candidate contributes its score breakdown, bottom level, release counts, cost estimates, rank-exactness flags, and skip reason (`conflict` / `quota-exhausted` / `token-budget` / `launch-failed`, plus `yaml-error` / `external-lock` / `blocked-recompute` / `already-active` for candidates dropped before scoring) to the cycle report, the `--json` output, and `events.jsonl`.
* **Preserving pre-scoring exclusions**: Candidates dropped before scoring (invalid YAML, external lock, recompute-blocked, already running) are kept as unselected decisions with their own reason and real raw rank/cost metadata — an invalid-YAML task in particular is still processed in apply mode (it is moved to `status:blocked-*`), so dropping it or filling its diagnostics with placeholder zeroes would hide useful evidence.
* **Separating selection from actual launch**: Scheduling selection and actual launch are distinct. A task whose launch slot could not be reserved, or whose `create_worktree_and_launch` failed, is downgraded to `launch-failed` by `reconcile_decisions_with_launches`, so the report never disagrees with `CycleReport.selected`.

---

## 4. Execution Profiles & Model Resolution

To decouple a subtask's execution characteristics (e.g., "requires deep reasoning," "routine fast code generation," "standard balanced") from concrete LLM vendor models and runtime target environments (Claude Opus/Sonnet/Haiku, GPT-5.6 Sol/Terra/Luna, etc.), Orchestune adopts an abstract **Execution Profiles** mechanism (#663 / #668 / #669 / #670).

```mermaid
graph LR
    subgraph Plan ["Task Definition (Issue Footprint)"]
        EP["execution_profile: deep-reasoning<br/>(Abstract profile name)"]
    end

    subgraph Config ["Repository Configuration (orchestune.toml)"]
        CFG["[execution_profiles.deep-reasoning]<br/>claude-cli: model = 'opus', reasoning_effort = 'high'<br/>codex-cli: model = 'gpt-5.6-sol', reasoning_effort = 'high'<br/>cloud-routine: model = 'claude-opus-5'"]
    end

    subgraph Resolver ["L2: resolve_execution_profile (Deterministic)"]
        RES["ExecutionSelection<br/>(profile, model, reasoning_effort, reason)"]
    end

    subgraph Target ["L2: DispatchTarget (Launch)"]
        T1["claude-cli / agy-cli: --model ..."]
        T2["codex-cli: --model ... -c model_reasoning_effort=..."]
        T3["cloud-routine / codex-cloud: API payload"]
        T4["grok-cli: --model ... --effort ..."]
    end

    EP --> Resolver
    CFG --> Resolver
    Resolver --> RES
    RES --> Target
```

* **Design Philosophy (Separation of Concerns & Portability)**:
  `decomposition_plan.md` and child issue Footprint YAML blocks specify abstract profile names such as `execution_profile: "deep-reasoning"` or `execution_profile: "fast-code"` rather than vendor-specific model strings (e.g., `claude-opus-5`) or target CLI flags. When running locally with `claude-cli` or `codex-cli`, or dispatching on CI via `cloud-routine` or `codex-cloud`, the abstract profile maps deterministically to target-appropriate models without rewriting issues or plan files.
* **Target Capability Mapping**:
  `orchestune/dispatch/execution_profiles.py`'s `resolve_execution_profile` is a pure deterministic function that resolves models and reasoning effort based on `[tool.orchestune.execution_profiles]` (or `[execution_profiles]`):
  * `claude-cli`: Attaches `--model <model>` and `--effort <effort>` to CLI invocations.
  * `agy-cli`: Attaches `--model <model>`. If `reasoning_effort` is configured, logs a warning and safely skips the unsupported setting.
  * `codex-cli`: Attaches `--model <model>` and `-c model_reasoning_effort=<effort>`.
  * `grok-cli`: Attaches `--model <model>` and `--effort <effort>` (the effort value is passed through unvalidated).
  * `cloud-routine`: Sets `model` in the API fire payload.
  * `codex-cloud`: Configures Codex Cloud task parameters.
  Unsupported target options degrade safely (warning logged, parameter omitted) without aborting the dispatch cycle.
* **Responsibility Boundary with the #660 Scheduler**:
  * **#660 Scheduling Engine**: Decides **"WHEN" and "WHICH"** candidate tasks to launch based on DAG topology, Precedence DAG bottom level (critical path), downstream release count, token cost estimation, rework risk, concurrency limits, and token window budgets.
  * **Execution Profiles**: Decides **"HOW"** the selected tasks execute by deterministically resolving the abstract profile into concrete model and reasoning effort parameters for the target.
  * The scheduler operates without knowledge of model strings or reasoning tiers, and the profile resolver does not influence candidate ranking or quota gating.
* **Fallback & Degradation Guarantees**:
  * Unspecified or `null` execution profiles resolve to `default_execution_profile` (default: `balanced`).
  * Unknown profile names log a warning and deterministically fall back to `default_execution_profile`.
  * When no execution profile configuration is present, resolves to `default_execution_profile` with `None` (delegating to the target's built-in default).
  * Selected profile, model, reasoning effort, and resolution reasons are persisted in `ActiveWorktree` and `CompletedWorktree` (`run_state.json`), and recorded in CycleReports, GitHub Step Summaries, event logs (`events.jsonl`), and parent issue comments.

---

## 5. Ordinary Footprint Overlap vs. the Shared-Contract Gate

The overlap analysis above (`dag/similarity.py`) adds a similarity conflict edge only when subtasks' **declared** `footprint`/`symbols` strings actually match (or score above the weighted cosine-similarity threshold). That works well for the common case of multiple tasks editing an already-existing file, but greenfield decomposition plans have a different failure mode.

Consider several subtasks that each need to establish or edit a **shared extension point that does not exist yet** — a format registry, a CLI wiring module — with each assuming a different plausible path for it. Since none of their declared footprints share a literal string, the existing overlap detection has nothing to match on and cannot catch the case.

To address this, Stage 1 of the `orchestune` skill asks the planner to explicitly identify such shared extension points (registries, CLI wiring, dependency manifests, public API index files) up front, create a dedicated `shared-contract` / `integration-scaffold` subtask that owns them, and tag every subtask involved — owner and dependents alike — with a matching `shared_contract: <id>` value. This is the most reliable signal, since it does not rely on literal string matching at all.

`orchestune/dag/contracts.py`'s `find_unowned_shared_contract_hotspots` backs this up in two tiers:

1. **Subtasks sharing the same `shared_contract` tag.**
2. ***Every* subtask regardless of tagging**, grouped where the `footprint` falls into the same category *and* the same directory (scoping by directory keeps unrelated sibling packages — `packages/auth/__init__.py` vs. `packages/payments/__init__.py` — from being flagged as the same hotspot).

The conflict edge and exclusion rules compare as follows:

| Type | Trigger Condition | `reason` | `dag_ignore_patterns` Effect | Non-blocking Warning (`Warnings:`) |
| :--- | :--- | :--- | :--- | :--- |
| `similarity` | Declared `footprint`/`symbols` overlap and IDF-weighted cosine similarity exceeds threshold (`dag/similarity.py`) | `similarity` | Excludes matching paths from similarity calculation | None (also never suppresses shared-contract warnings) |
| `shared-contract` | Writer pairs sharing the same `shared_contract` tag (Tier 1) | `shared-contract` | No effect (does not undo explicit-contract writer classification or exclusion) | Emitted when pairs are mutually unreachable in Precedence DAG (excluded if already covered by `shared_contract:C` edge of the same contract C) |
| `shared-document` | Exact normalized-path match on `.md` files under repository-root `docs/` (`dag/documents.py`) | `shared-document` | Affects automatic document edges only | None (sharing a document alone adds no unowned warning; never suppresses shared-contract warnings) |
| `hotspot` (Tier 2) | Writer pairs (regardless of tagging) whose `footprint` falls into the same shared category and same directory | `shared-contract-hotspot` | Filters matching paths out of heuristic exclusion edges (not applied to warning generation, so warnings may still appear without an exclusion edge) | Emitted when pairs are mutually unreachable in Precedence DAG (pairs already flagged by Tier 1 are not re-flagged) |

**Exclusion constraints and warning rules**:
Writer pairs in either tier become exclusion constraints in the Conflict Graph, and a non-blocking `Warnings:` entry appears in `orchestune-dag`'s output when the group contains a pair that is not reachable from the other in the Precedence DAG.
* **Excluding already-protected pairs**: A writer pair of the same explicit contract C is excluded from the warning when the Conflict Graph holds an edge with `reason="shared-contract"` whose `resources` include `shared_contract:C`; similarity, shared-document, and hotspot edges, or edges of another contract, never suppress it. When only some pairs are unresolved, only those pairs are listed.
* **Warning meaning and separation of exclusion from precedence**: The wording does not assert parallel execution: it says the DAG precedence is unspecified and the contract owner / ordering need to be confirmed — exclusion and precedence are separate facts, and an exclusion edge never implies `depends_on`.
* **Conservative behavior without a Conflict Graph**: Calling `find_unowned_shared_contract_hotspots` directly without a Conflict Graph skips the exclusion check and keeps the conservative behavior.
* **Reachability, not connectivity**: A warning fires when some pair in the group cannot reach the other via explicit `depends_on` edges in either direction. Two subtasks that merely share a common ancestor — both `depends_on` the same `shared-contract` task, as in `shared -> csv` and `shared -> yaml` — are not ordered relative to *each other* and can still run in parallel, so the gate keeps warning about such pairs even though both declare a dependency on the owner.

> [!NOTE]
> **Why Tier 2 inspects every subtask regardless of tagging (#175 review)**: If Tier 2 skipped tagged subtasks and only one of two subtasks writing to the same file remembered to set `shared_contract` (a plausible authoring mistake), Tier 1 alone would never compare them — each would sit alone in its own group — and the exact race this gate exists to catch would slip through. Pairs already flagged by Tier 1 are tracked and not re-flagged by Tier 2.

The directory scoping does mean the tier-2 heuristic cannot catch cases where the shared file is guessed at entirely different paths in different directories (the original registry-naming scenario). That is what the explicit tier-1 `shared_contract` tag is for.

**Writers vs. consumers**:
The `shared_contract` tag only means "participates in this contract," not "writes to the shared file." A dependent subtask that merely `depends_on` the owner and never touches the shared file in its own `footprint` — a pure consumer, reading or importing it — can carry the same tag.

`find_unowned_shared_contract_hotspots` therefore only compares subtasks judged to be actual *writers*: either their `footprint` contains a path matching one of the shared-extension-point categories, they declare a shared document (below) in their `footprint`, or they explicitly set `writes_shared_contract: true`. A consumer that reads a document without listing it in `footprint` is not a writer. Pure consumers, and any writer/consumer or consumer/consumer pairing, are never flagged, since there is no write race to warn about.

**Exact-match exclusion for shared documents (#724)**:
Because of IDF weighting, a document touched by many tasks carries little relative weight, so declaring the same document can still fall below the similarity threshold and produce no conflict edge. `orchestune/dag/documents.py` therefore excludes `.md` files under the repository-root `docs/` by **exact match of the normalized path**.

* **Scope and matching rules**: Includes `docs/README.md` and `.md` documents at any depth under `docs/`; paths and extensions are case-sensitive. Different documents — another file in the same directory, or the other language's file — are not exclusive from document detection alone.
* **Edge attributes and coexistence**: The edge has `reason="shared-document"` and `resources` = the shared document paths; it is independent of the similarity threshold, coexists with `shared-contract` edges, and is kept even for pairs already ordered by `depends_on`.
* **Explicit contracts and `dag_ignore_patterns`**: To keep a contract from being edited concurrently, declare the same `shared_contract` as an explicit writer, and add `depends_on` if ordering is also required. `dag_ignore_patterns` only affects the automatic document edges and does not undo explicit-contract writer classification or exclusion.
* **Warning boundary**: Sharing a document alone adds no "unowned" warning; prerequisites other than the document itself (API contracts, generated artifacts) are expressed by the planner through `depends_on`.

---

## 6. Reconciling the Decomposition Plan against the Codebase (Staleness Detection)

Where the two subsections above both deal with conflicts **between subtasks**, this one reconciles the **decomposition plan against the current repository**. It is a different axis.

A plan written before a refactor (files split, functions moved or renamed) can point at a code snapshot that no longer exists. At Issue-creation time, `orchestune/dag/symbol_verification.py` verifies whether declared `symbols` can be found in the source code files listed in `footprint` (`provisioning.py` calls `find_missing_symbols`). Python (`.py`) is verified using the standard `ast` module, while TypeScript/JavaScript (`.ts`, `.tsx`, `.js`, etc.), Rust (`.rs`), and Go (`.go`) are verified via in-process static syntax parsing with Tree-sitter.

Whether the `footprint` paths themselves exist is checked separately, by `find_missing_footprint_paths` against the filesystem, when `orchestune-dag` runs with a repository root — not through syntax parsing, and not at Issue-creation time.

### Rationale for Tree-sitter for Multi-Language Parsing
For polyglot support, in-process **Tree-sitter** is chosen over background LSP (Language Server Protocol) processes or external CLI tools:
- **Determinism and Speed**: Deterministic C-FFI syntax parsing runs in sub-milliseconds on single files. It introduces zero server-startup or project-wide re-indexing overhead in stateless CI environments or short-lived CLI invocations.
- **Portability**: Pre-built binary wheels are available across Windows, Linux, and macOS for `tree-sitter` and the language grammar packages (TypeScript, JavaScript, Rust, Go), without requiring a local C compiler.
- **Architectural Boundary (L2 Domain Layer)**: `symbol_verification.py` belongs to Layer 2 (Domain layer). Running pure in-process library calls satisfies L2 architectural invariants without spawning subprocesses or reaching across to Layer 1 (`orchestune/infra/`).

Symbol collection combines **two walks with different purposes**:

1. **The full set of defined names (`defined_names` / `_collect_all_names`)**:
   Includes class/type names, `Type.method` (`Class.method`) qualified names, and all top-level identifiers. Rust `impl` block methods and Go receiver methods (`ReceiverType.Method`) are also collected with type qualification so that planned methods and struct members match.
2. **The top-level / module-scope candidate set (`top_level_names` / `_collect_top_level_names`)**:
   Used to loosely match module-qualified notation (`db.get_connection`) on its final segment. Local variables inside functions or methods are strictly excluded from this set to prevent unoccurring bare symbols from matching unrelated local variables.

The restricted walk follows Python's scoping rules. `if` / `try` / `with` / loops / `match` bind what they contain into the *enclosing* scope, so their bodies are flattened into it (a conditionally defined top-level function, or a conditional assignment, are the typical cases). Function and class definitions open a new scope of their own and are not recursed into. A conditionally defined *method* is therefore not picked up here, but by the first, whole-tree walk, which flattens each class body separately.

**When the check is skipped**:
Any of the following conditions skips verification entirely, returning an empty result (`()`) without leaving a note, because declaring a symbol "missing" without sufficient material to judge would be a false positive:

* The `footprint` contains no existing supported source code file at all.
* Any supported file in the `footprint` cannot be parsed (a syntax error or decoding error).
* The `footprint` contains a source code file of an unsupported language, preventing completeness guarantees (non-code files like Markdown or TOML configs are ignored).

Note, though, that **right after a refactor splits or renames files, the `footprint` paths may be exactly the ones that no longer exist**. The check tends to go quiet in precisely the situation it is meant for.

Ordinary `import` bindings are not collected. As an exception, when the module has a single standalone static `__all__` definition at module scope, the checker adds the intersection of module-scope `ImportFrom` bindings and `__all__` as AST-declared candidates.

<details>
<summary>Exact AST conditions and constraints for the __all__ re-export exception</summary>

* **Qualification**: Applies only when the module has exactly one standalone `__all__ = [...]` or value-bearing `__all__: T = (...)`, its value is a list or tuple of string literals only, and no other module-scope statement reads, binds, or deletes `__all__`.
* **Included imports**: Relative imports and module-scope imports under `if` / `try` are included; an import alias contributes its alias.
* **Excluded forms**: A name listed only in `__all__`, a star import, ordinary `import pkg`, and a future import do not contribute. Dynamic, conditional, or mutated `__all__` forms are not interpreted, so only import candidates are withheld (local definitions are still collected).
* **Scope and non-execution**: Function and class bodies are separate scopes, and import sources are neither opened nor executed.
* **Non-guarantees**: These are AST-declared candidates and do not guarantee that an import succeeds or an attribute exists at runtime. Re-exporting a class name does not imply its methods.

</details>

**This check does not block.** A symbol that isn't found may mean "the plan went stale in a refactor" or "this subtask is about to create it", so Orchestune does not decide: it leaves a neutral note in the Issue body and lets the implementing agent and the human judge — one application of [2.2 Determinism](../architecture.md#determinism)'s "the LLM judges, Python owns the automated shared-state transitions".

---

<a id="dependency-three-layers"></a>

## 7. Three layers of runtime dependency evaluation

The dispatcher applies three runtime dependency layers in order without merging their responsibilities:

1. **Identity Resolution** (`dependencies.resolution`) resolves body `depends_on` and native `blocked_by` declarations to dependency Issue numbers. Body `subtask_id` values are scoped by parent Issue; missing, ambiguous, and unknown-parent cases remain `unresolved` diagnostics. An unresolved dependency never becomes “no dependency.” Raw `Task` declarations stay inside this identity boundary, while the frozen `CycleTask` exposed to consumers contains no raw dependency declarations.
2. **Lifecycle Assessment** (`dependencies.assessment`) classifies resolved Issues once in the priority order `COMPLETED > CHANGES_REQUESTED > CI_PASSED_UNMERGED > WAITING`. `CI_PASSED_UNMERGED` is an observed fact, not stack permission. Resolved classifications and unresolved dependency diagnostics remain separate.
3. **Use-case Policy** (`dependencies.policy`) lets launch, rebase, base recovery, and other consumers select a safe target from the same assessment. Consumers do not reimplement Identity or Lifecycle meaning, and uncertainty fails closed.

Effective completion includes `DONE`, `NOT_NEEDED`, a completion confirmed by `record_completion` in the current cycle, and a verified prior merge. It never depends on whether `subtask_id` is present. An initially observed `DONE` + `QUEUED` primary-label conflict is incomplete, while confirmed same-cycle completion or verified prior-merge evidence takes precedence over that initial conflict.

<a id="dependency-stack-contract"></a>

### 7.1 One-level stack contract

The direction is always **A depends on B**: A is the dependent and B is the dependency. This is not an arbitrary-depth recursive stack rescue for A → B → C; A may stack on B only when all four conditions below hold:

| Check | Required Condition (all 4 must hold) | Rejection Cases |
| :--- | :--- | :--- |
| A's direct dependency | A has exactly one unfinished direct dependency, and that dependency B is `CI_PASSED_UNMERGED` | Zero or multiple unfinished direct dependencies, or B is not `CI_PASSED_UNMERGED` |
| B's dependencies | Every dependency of B is `COMPLETED` | An unfinished C on which B depends (multi-level A → B → C stacking is rejected) |
| B's branch | B has a known canonical branch | B's branch is missing |
| Assessment & diagnostics | Both A and B have an Assessment and no unresolved diagnostics | Missing Assessment for A or B, or an unresolved diagnostic at either level |

See the [consumer fallback table](integration.md#dependency-target-fallback) for what each caller does when the shared policy returns no target.

<a id="dependency-ordering"></a>

### 7.2 Deterministic candidate, Skip, and selected ordering

The candidate population combines queued candidates and safe stack candidates, then normalizes them in ascending Issue-number order. `SkipRecord` values, including preselection exclusions, are stabilized by `(issue_number, reason, detail)`. Only the selector's final `selected` sequence is in score order, with ascending Issue number as the tie-breaker; it is distinct from candidate order. The dispatcher does not reselect after each launch in one batch, so a launch recorded during that batch affects selection in the next dispatch cycle.
