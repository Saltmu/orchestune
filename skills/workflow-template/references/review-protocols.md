# Review Protocols (Low-Frequency & Exception Paths)

Self-contained protocols externalized from [review-loop.md](review-loop.md) so the routine Step 11 path stays compact.

## Wait process anti-patterns and PID handling

Anti-patterns: `pgrep -f` / `pkill -f` (e.g. `pgrep -f "wait_for_review.py"`) self-matches the caller's command line and hangs or terminates the shell; use the tool's session/task ID instead.
If shell PID handling is unavoidable, store `$!` in the same parent shell and use `wait "$PID"` for exit status; `wait` cannot be used from another shell, and `kill -0` only checks liveness, not completion or success.

## Exit codes and SHA verification

- **Exit 0**: round content acquired (never a pass verdict); apply the per-finding decision procedure.
- **Exit 11**: reviewer in progress; re-run `--no-post --round <n>` (MCP: re-fetch/re-evaluate); never `done`.
- **Exit 20 / 21**: timeout (`--timeout`, default 1800s) or stalled tracker (`--stall-grace`, default 600s); `--output-file` holds the `unavailable` diagnostic.
  After confirming termination, resume once with `--no-post --round <n>`. Switch reviewer only on explicit human choice (`--switch-reviewer`);
  else `orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout` (or `review-stalled`).
- **Exit 30**: snapshot lacked target-round result or was partial/stale/legacy (not "ambiguous"); online Codex Completed without content is telemetry, never pass; re-run `--no-post`.
- **Exit 2**: invalid arguments/table; record, fix, or escalate. **Exit 12**: round limit reached; see below.

SHA rules: review commit -> `review_commit`; comment-only -> `trigger_head_verified` only when head marker matches `current_head_sha`, else `unknown`. Never substitute requested/current SHA unconditionally.

## MCP posting (GitHub MCP / App)

The MCP client (not the offline CLI) posts one combined normal PR comment (`issue_comments`): judgments + next trigger. The CLI validates/evaluates only; never posts, polls, or calls `gh`.

1. **Snapshot v1**: set `snapshot_version` 1, `repository`, `pr_number`, `acquisition` (`started_at`, `observed_at`, `head_before`/`head_after` as `{sha, fetched_at}`);
   fetch PR HEAD, all pages of `issue_comments`/`reviews`/`inline_comments`, then HEAD again (`completeness` = `complete` only when full).
   Differing HEADs, partial sections, or age > `--max-snapshot-age` (300s) -> re-fetch. Legacy snapshots without `snapshot_version` return Exit 30 for `--round`/`--body-file`/`--validate-request`.
2. **Validate**: run `uv --cache-dir .orchestune/uv-cache run python scripts/wait_for_review.py --pr <PR_NUMBER> --bot-name <bot> --review-state-file <session-dir>/review-state.json --validate-request [--body-file <session-dir>/review-reply.md] --output-file <session-dir>/review-request.json`.
   Next round n = max trigger + 1 (max 5; `--max-rounds` 1-5 cannot raise it; Exit 12 beyond); reviewer inherited (`--switch-reviewer` needs user instruction).
   Proceed only on `validation_status: valid`; `already_posted` -> skip posting and resume.
3. **Post once**: post receipt's `trigger_body` to `issue_comments` (`@<bot> review`, reply body for n >= 2, `<!-- orchestune:review-trigger bot=<bot> -->`, `<!-- orchestune:review-round <n> -->`, `<!-- orchestune:review-head <40-hex HEAD SHA> -->`).
   Re-check HEAD/existing round before posting; save id/URL/created_at and re-fetch to verify. Never resend on unknown failure without re-fetching.
4. **Evaluate**: re-fetch snapshot and run `uv run python scripts/wait_for_review.py --pr <PR_NUMBER> --bot-name <bot> --review-state-file <session-dir>/review-state.json --round <n> --output-file <session-dir>/review-result.json`.
   Validates `reply_validation` for n >= 2 and derives `trigger_head_verified`/`review_commit`/`unknown`. `orchestune agent complete` re-verifies fresh evidence itself.

## Terminal judgment posting (round limit)

When judged round r >= `MAX_REVIEW_ROUNDS` (5), no further trigger is possible (Exit 12 beyond; `--max-rounds` 1-5 cannot raise it). Freeze the PR at the reviewed HEAD (no commits/pushes/fixes) so the done gate's HEAD check passes.

1. File an independent follow-up Issue for every open final-round row (`judgment: adopt` not fixed, `needs_information`, or `status: unresolved`; may group by footprint overlap).
   Give it a new `subtask_id`, remainder Footprint, `parent_issue_number: null`, and `depends_on: []`.
   Do not copy the source parent number, the source `subtask_id`, `owner_kind`, `claim_id`, or `reservation_kind`.
   Record the link with `blocked-by #<source Issue>` and the source PR or finding URL even when the source has a `subtask_id` (`depends_on` names only another task in the same DAG).
   Do not add a native sub-issue of the source parent EPIC or edit the parent's manifest (a queued label does not decide parentage). Minimal Footprint:

```yaml
subtask_id: followup-unique-id
footprint:
  - path/to/affected-file.py
symbols: []
depends_on: []
parent_issue_number: null
```

   After creation, read back the Issue body and the native parent; use it as `evidence` only when `parent_issue_number: null` and there is no native parent.
   If read-back fails, do not post the final judgment table or advance to done; on unknown create response, search first and do not file a duplicate.
2. **Table**: mark those rows `status: deferred` with the open same-repo follow-up Issue URL/`#<N>` in `evidence`; zero `status: unresolved` rows may remain.
3. **Comment**: check existing PR comments first to avoid reposting. Start `review-reply.md` with `<!-- orchestune:review-reply -->`, `Round X/5`, and `orchestune-review-judgments` (no `@<bot> review` or trigger/round/head/selection markers).
   Post once via `gh pr comment <PR_NUMBER> --body-file <session-dir>/review-reply.md` (or MCP `issue_comments`).
4. **Complete**: verify posting, then run `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md` (do not repost if `complete` fails).
5. **Post-limit HEAD advance (`--post-limit-followup`)**: verify CI before Round 5. If HEAD advances after Round 5 keeping ancestry, confirm green CI, file an independent OPEN follow-up Issue (Step 1 rules) for `reviewed_head_sha..HEAD`,
   post `<!-- orchestune:review-reply -->`, and run `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md --post-limit-followup <N>`.
6. **Fallback**: run `orchestune agent complete --apply --issue <N> --result blocked --reason review-round-limit` if neither Round 5 `done` path applies.

## Trigger failure diagnosis

Same reviewer/HEAD resumes (`--no-post` never POST/PATCH); replacements declare `review-replaces` and retire old markers (`--repair-trigger-markers` retries cleanup only). Exit 20: check workflow actor/allow-list and `<!-- orchestune:review-trigger bot=... -->` via `gh run list` / `gh run view`. Exit 21: stalled tracker. Exit 30: snapshot lacked target-round content.

## Local CLI and Subagent Review Backends (without GitHub App)

When `review-backend` is `"local-cli"`, `"subagent"`, or `"auto"` after GitHub App Exit 20/21 fallback (preserve round count and reviewer):
1. **Local CLI (`local-cli`)**: `orchestune review local --pr <PR_NUMBER> --reviewer <claude|codex|agy|grok> [--round <n>] --output <session-dir>/local-review-evidence.json`.
2. **Subagent (`subagent`)**: independent subagent writes findings JSON (with `reviewed_head_sha`) to `<session-dir>/subagent-review-input.json`,
   then run `orchestune review record-subagent --pr <PR_NUMBER> --input <session-dir>/subagent-review-input.json --output <session-dir>/local-review-evidence.json [--reviewer <name>] [--round <n>] [--expected-head <sha>]`.
3. **Complete**: write `orchestune-review-judgments` in `<session-dir>/review-reply.md`, post PR comment, re-run CI & backend if HEAD advances,
   then run `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <reviewer> --review-reply <session-dir>/review-reply.md --local-review-evidence <session-dir>/local-review-evidence.json`.
