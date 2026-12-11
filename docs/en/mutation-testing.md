# Mutation Testing

Operating procedure for the core-module-only, nightly, report-only mutation
testing introduced in #2371.

## Policy

- Targets are limited to core modules where a logic slip is expensive and
  logic density is high. The whole package is never mutated.
- Execution happens only in the nightly GitHub Actions workflow
  (`.github/workflows/nightly-mutation.yml`). It is not a PR gate and is not
  part of local CI: the test suite is heavy, and gating on mutation results
  would kill development speed.
- Surviving mutants never fail the job, and there is no kill-rate threshold.
  The numbers exist to watch the trend.
- The canonical configuration is `[tool.mutmut]` in `pyproject.toml`, which
  declares the target modules and their covering test files.

## Target modules

| Module | Rationale |
| :--- | :--- |
| `orchestune/dispatch/gc/closed_target.py` | Pilot target from 2026-12-01 (89% kill rate within tested lines); kept for baseline comparison |
| `orchestune/integrator/review_gate.py` | The fail-closed gate itself; a silent slide to fail-open is the most dangerous failure mode |
| `orchestune/dispatch/status_dependency_policy.py` | Dependency promotion policy; decides blocked/queued transitions |

Expanding the target set is decided only after measuring nightly runtime and
the triage load described below.

## Running locally

```bash
uv sync --frozen
uv run mutmut run            # incremental; results are cached under mutants/
uv run mutmut results        # list surviving mutants
uv run mutmut show <id>      # diff for one mutant
uv run mutmut export-cicd-stats   # aggregate counts into mutants/mutmut-cicd-stats.json
```

`mutants/` is a working directory and is never committed (gitignored).

## Reading the report

Each nightly run produces two outputs:

- Job summary: the `mutmut-cicd-stats.json` aggregate (killed / survived / total, etc.)
- `mutation-report` artifact: `mutation-results.txt` (survivor list) and the stats JSON

## Triaging surviving mutants

A report without triage decays into noise, so the following is mandatory
operations, not an optional extra.

- **Cadence**: triage the latest nightly report roughly once a month, and
  again right after expanding the target set.
- **Owner**: the maintainer (or a delegated agent) drafts the triage; the
  maintainer makes the final call.
- **Classification**: each survivor is classified as one of:
  1. **Real gap**: weak assertion or missing condition check. File a
     test-strengthening issue naming the module, the mutant diff, and the
     verification to add.
  2. **Equivalent mutant**: the mutation does not change behavior. Record the
     reason; if it recurs, consider excluding it via `do_not_mutate` /
     `do_not_mutate_patterns`.
  3. **Dead code**: unreachable or unnecessary code. File a removal issue.
- **Records**: keep triage outcomes as references to the filed issues, and
  append kill-rate movement to the baseline table.

## Baseline

Measured locally on 2026-12-11 (Python 3.13). With
`mutate_only_covered_lines = true`, kill rates cover only lines exercised by
the declared test files.

| Module | Mutants | Killed | Survived | Kill rate |
| :--- | ---: | ---: | ---: | ---: |
| `closed_target.py` | 623 | 483 | 140 | 77.5% |
| `review_gate.py` | 261 | 150 | 111 | 57.5% |
| `status_dependency_policy.py` | 16 | 16 | 0 | 100% |
| Total | 900 | 649 | 251 | 72.1% |

The pilot's 89% was measured with an ad-hoc setup (different mutmut version
and test selection), so it is not directly comparable; trend tracking starts
from this baseline. The low kill rate of `review_gate.py` is the primary
subject of the first triage.

## Related

- #2359 Requirement/test semantic-proximity audit (an orthogonal angle: that
  one measures semantic closeness between requirements and tests, this one
  measures assertion strength)
