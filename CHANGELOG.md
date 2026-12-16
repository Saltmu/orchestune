# Changelog

All notable changes to Orchestune are documented in this file.

## Unreleased

### Breaking Changes

- **Local execution CLI renamed (`orchestune trial` -> `orchestune local`)**:
  - Replaced `orchestune trial {start,status,resume,result}` with `orchestune local {start,status,resume,result}`.
  - New local execution state, isolated worktrees, and branches are stored under `.orchestune/local/` and `orchestune/local/<id>`.
  - Interactive plan confirmation prompt changed to `この計画で実装しますか？ [y/N]: ` (accepting `y` or `yes`).
  - Legacy `orchestune trial` state under `.orchestune/trials/` and existing `trial/<id>` worktrees/branches are **neither migrated nor deleted** automatically.
