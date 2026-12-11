# TDD & Local CI Reference (Steps 3–9)

Run all commands from the claimed task worktree. Replace `<...>` with your project's commands.

## 3–8. Reproducer, Baseline, and Red/Green TDD

1. **Reproducer (bug fixes)**: Add a minimal failing test and confirm Red with `<TEST_COMMAND>`.
2. **Baseline**: Confirm environment readiness (`<INSTALL_COMMAND>`), then run `<BASELINE_RECORD_COMMAND>` (or run `<TEST_COMMAND>` on unmodified code and note pre-existing failures/bloat warnings).
3. **Test-first & implement**: Add tests covering new/changed behavior, confirm Red (`<TEST_COMMAND>`), implement minimal code until Green, then add boundary and error-handling cases.
4. **Failure analysis**: If the same failure repeats 2+ times, record root cause, hypothesis, and a concrete alternative; escalate after 3 failed attempts (`blocked` in non-interactive mode, or ask user).

## 9. Mandatory Local CI Verification

Run `<CI_ENTRYPOINT>` (and `<BASELINE_CHECK_COMMAND>` if available) before committing/pushing:
- **Format/Lint**: `<FORMAT_LINT_COMMAND>`
- **Type Check**: `<TYPE_CHECK_COMMAND>`
- **Tests**: `<TEST_COMMAND>` (zero new failures beyond baseline)
- **Bloat warnings**: Autonomously refactor new/worsened bloat without pausing for approval (escalate after 3 failed refactors), then re-run checks.
