# Review Protocols

Low-frequency and exception protocols for the Step 11 review loop, externalized from [review-loop.md](../../skills/local-ci-developer/references/review-loop.md) so the routine path stays compact. The review loop is the entry point; this document is the canonical home of the protocols below.

## Wait process anti-patterns and PID handling

Anti-patterns: `pgrep -f` / `pkill -f` (e.g. `pgrep -f "wait_for_review.py"`) self-matches the caller's command line and hangs or terminates the shell; use the tool's session/task ID instead of shell process searches.
If shell PID handling is unavoidable, store `$!` in the same parent shell and use `wait "$PID"` for exit status; `wait` cannot be used from another shell, and `kill -0` only checks liveness, not completion or success.

## Exit codes and SHA verification

`wait_for_review.py` exit codes govern acquisition and control flow only — never pass/fail:

- **Exit 0**: round content acquired (with or without findings). Apply the per-finding decision procedure.
- **Exit 11**: reviewer still in progress. Re-run `--no-post --round <n>` (or re-fetch/re-evaluate in MCP mode); never advance to `done`.
- **Exit 20 / 21**: timeout (`--timeout`, default 1800s) or stalled tracker (`--stall-grace`, default 600s). `--output-file` contains the `unavailable` diagnostic. After confirming the process terminated, resume once with `--no-post --round <n>`. Switch reviewer only on explicit human instruction (`--switch-reviewer`); otherwise run `orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout` (or `review-stalled`).
- **Exit 30**: snapshot had no target-round result, or was partial/stale/legacy (not "ambiguous"). Online Codex "Completed" without content is telemetry, never a pass; re-run `--no-post` and do not judge.
- **Exit 2**: invalid arguments or judgment table; record/fix and escalate if unresolved.
- **Exit 12**: round limit reached; follow [Terminal judgment posting (round limit)](#terminal-judgment-posting-round-limit).

SHA verification: a GitHub review commit yields `review_commit`; comment-only acquisition yields `trigger_head_verified` only when the trigger head marker matches `current_head_sha`, otherwise `unknown`. Never substitute `requested_head_sha` or `current_head_sha` unconditionally; `reviewed_head_sha` keeps its review-commit-only meaning.

## MCP posting (GitHub MCP / App)

The MCP client, not the offline CLI, posts one combined normal PR comment (`issue_comments`): judgments for the previous round plus the next trigger. Never use an inline reply, a GitHub review, or two separate comments. The CLI validates and evaluates only: it never posts, polls or calls gh.

1. Snapshot v1: set `snapshot_version` 1 (not the result's `schema_version`), `repository`, `pr_number` and `acquisition` (`started_at`, `observed_at`, `head_before`/`head_after` as `{sha, fetched_at}`);
   fetch the PR HEAD, every page of `issue_comments`, `reviews` and `inline_comments` as raw MCP records, then the HEAD again, and declare each `completeness` section `complete` only when fully fetched.
   Differing HEADs, partial sections or an age over `--max-snapshot-age` (default 300s) mean re-fetch; never substitute the local Git HEAD or a CLI SHA.
   A snapshot without `snapshot_version` is legacy: it keeps its old reading but cannot prove round/trigger/HEAD, so `--round`, `--body-file` and `--validate-request` return Exit 30 for it.
2. Before posting (after tests, local CI, commit and push), take a fresh snapshot and run `uv --cache-dir .orchestune/uv-cache run python scripts/wait_for_review.py --pr <PR_NUMBER> --bot-name <bot> --review-state-file <session-dir>/review-state.json --validate-request [--body-file <session-dir>/review-reply.md] --output-file <session-dir>/review-request.json`.
   The next round n is the highest trigger round on the PR plus 1 (max 5; `--max-rounds` 1-5 cannot raise it; Exit 12 beyond: see "Terminal judgment posting"); the reviewer is inherited (`--switch-reviewer` only on explicit user instruction).
   n = 1 needs no table; n >= 2 needs `review-reply.md` with exactly one `orchestune-review-judgments` table whose `round` is the judged previous round r and covers every current source of round r (up to its own boundary). Exit 2: fix the table, nothing is posted.
   The receipt (`operation: validate_request`) is a permit only with `validation_status: valid`; `already_posted` means that trigger exists or has no acquired result yet, so it is outstanding: skip posting and resume with its round. Any other status: do not post.
3. Post the receipt's `trigger_body` once as one normal comment: `@<bot> review`, the reply body (omitted when n = 1), then `<!-- orchestune:review-trigger bot=<bot> -->`, `<!-- orchestune:review-round <n> -->`, `<!-- orchestune:review-head <40-hex HEAD SHA> -->`.
   Just before posting re-check the HEAD and the PR for a comment with the same bot and round n: if one exists do not repost (if its HEAD or body differs, investigate), and if the HEAD, snapshot or previous-round sources changed, re-validate.
   Save the returned id, URL and created_at, then re-fetch and verify body, bot, round and HEAD. After an unknown failure, re-fetch first and never resend while posting is unconfirmed; resumes and retries use the same n.
   This is not atomic across clients, and reposting does not fix authorization failures.
4. Evaluate: re-fetch a fresh snapshot and run `uv run python scripts/wait_for_review.py --pr <PR_NUMBER> --bot-name <bot> --review-state-file <session-dir>/review-state.json --round <n> --output-file <session-dir>/review-result.json` (without `--round` the latest posted round is evaluated; re-running never posts or adds a round; do not pass `--no-post` or timeout options).
   `repository`, `reviewer`, `round`, `trigger_id`, `triggered_at`, `requested_head_sha`, `current_head_sha`, `reviewed_head_sha` and `review_target_sha` come from the posted trigger and the MCP evidence with the online meanings (`review_commit`, `trigger_head_verified` only when the trigger head equals the fetched head, else `unknown`);
   past rounds, later edits, inline comments of past reviews, trigger comments and telemetry are not this round's result. Round n >= 2 also validates the table inside the posted trigger body (`reply_validation`; an optional `--body-file` must match it).
   Exit 0 is acquisition only; Exit 11/30: re-fetch and re-evaluate without another trigger; a past round is context, never for completion.
   If Step 5/6 conditions are unmet or the PR HEAD changed after the snapshot, do not advance to done: `orchestune agent complete` re-verifies fresh evidence itself, so this JSON never passes the gate alone.

## Terminal judgment posting (round limit)

The judged round r is the final round when r >= `MAX_REVIEW_ROUNDS` (5): no further trigger is possible (Exit 12 beyond it; `--max-rounds` 1-5 can only lower the limit, never raise it to avoid this).
At the final round, freeze the PR at the reviewed HEAD: do not commit or push, and do not fix adopted findings, so the done gate's HEAD check still passes. Review target round r is preserved (e.g. Round 5/5 with `round: 5`).

1. File one independent follow-up Issue for every final-round row still open (`judgment: adopt` not fixed, `judgment: needs_information`, or `status: unresolved`); one Issue may group rows by footprint overlap. State each finding's source link, basis and fix plan.
   Give it a new `subtask_id`, a Footprint limited to the remainder, `parent_issue_number: null`, and `depends_on: []`. Do not copy the source parent number, the source `subtask_id`, `owner_kind`, `claim_id`, or `reservation_kind`.
   Record the link with `blocked-by #<source Issue>` and the source PR or finding URL even when the source has a `subtask_id`. A `depends_on` id names only another task in the same DAG.
   Do not add a native sub-issue of the source parent EPIC or an entry in that parent's manifest; joining the parent plan is a separate explicit plan change.
   A queued label does not decide parentage, and automatic dispatch is a separate explicit registration. Minimal Footprint:

```yaml
subtask_id: followup-unique-id
footprint:
  - path/to/affected-file.py
symbols: []
depends_on: []
parent_issue_number: null
```

   After creation, read back the Issue body and the native parent. Use the Issue as `evidence` only when `parent_issue_number: null` and there is no native parent.
   If that read fails, stop unverified: do not post the final judgment table or advance to done. If the create response is unknown, search again and do not file a duplicate.
2. Table: set those rows to `status: deferred` with the follow-up in `evidence` (a `https://github.com/<owner>/<repo>/issues/<N>` URL of this repository, or `#<N>`): an open Issue, never a PR, a closed Issue, another repository, or the task's own Issue/PR.
   `adopt` and `needs_information` rows may be deferred only in the final round; no `status: unresolved` row may remain.
3. Comment: check existing PR comments across all pages first; if a reply for the final round exists, reuse it and do not repost.
   Otherwise start `review-reply.md` with `<!-- orchestune:review-reply -->` as the first non-blank line, then `Round X/5` and the `orchestune-review-judgments` block for round r; never include `@<bot> review`, trigger, round, head or selection markers, preventing re-review.
   Post once: CLI/gh via `gh pr comment <PR_NUMBER> --body-file <session-dir>/review-reply.md`; GitHub MCP backend via `issue_comments` with that file's body.
4. Verify & complete: save the returned comment id and URL. If the posting response is unknown, re-fetch and check before any action; never resend without verification.
   After confirming posting, run `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md`; the gate re-validates each follow-up (a lookup failure is `evidence_missing`) and records `required_deferred`. If `complete` fails, do not repost.
5. Post-limit HEAD advance (`--post-limit-followup`): before triggering Round 5, verify local and remote CI pass so Round 5 is not consumed on a failing head. If HEAD advances after Round 5 completes (for example, a CI fix commit) while preserving ancestry (`reviewed_head_sha` is an ancestor of `HEAD`), confirm CI passes on the new HEAD, file an independent OPEN follow-up Issue covering the unreviewed diff (`reviewed_head_sha..HEAD`) following Step 1's independence rules (`parent_issue_number: null`, `depends_on: []`, verified by read-back), post the Round 5 `<!-- orchestune:review-reply -->` comment, and run `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md --post-limit-followup <ISSUE_NUMBER>`.
   The gate keeps the actual Round 5 SHA in `reviewed_head_sha`, records `post_limit_followup_issue`, and fails closed if round < 5, HEAD did not advance, ancestry fails (force-push), the follow-up Issue is invalid/closed/PR/self, or `--reviewer skip` / `--local-review-evidence` is combined.
   Manual Round 6+ reviews (including user-authorized clean reviews posted via `gh pr comment`): because `MAX_REVIEW_ROUNDS` (5) is intentionally hard-clamped, `wait_for_review.py` exits 12 and cannot emit structured trigger markers beyond Round 5. Completion validation still checks the latest structured Round 5 `reviewed_head_sha`, so a manual Round 6+ review alone cannot satisfy HEAD equality and triggers `review_head_mismatch`. When no later review is commit-bound to a different `commit_id`, close via `--post-limit-followup <ISSUE_NUMBER>` as above (referencing Round 5 in `review-reply.md`; the follow-up Issue may record the manual Round 6+ result as context). However, if the manual Round 6+ result is a GitHub review whose `commit_id` is bound to the advanced HEAD, `_acquire()` collects the open-ended Round 5 window as `current` and `_resolve_post_limit_target()` still raises `review_head_mismatch` even with `--post-limit-followup` (referencing Round 5 in the reply does not exclude it); in that case, use the item 6 `blocked --reason review-round-limit` fallback.
6. Fallback (blocked): use `orchestune agent complete --apply --issue <N> --result blocked --reason review-round-limit` only as a final fallback when neither Round 5 `done` path applies (a limit lowered with `--max-rounds < 5`, unresolved CI failure, non-ancestor history rewrite, or inability to file a follow-up Issue).

## Local CLI and Subagent Review Backends (without GitHub App)

When `review-backend` is `"local-cli"`, `"subagent"`, or `"auto"` after a GitHub App Exit 20/21 fallback:

1. **Local CLI (`local-cli`)**: run `orchestune review local --pr <PR_NUMBER> --reviewer <claude|codex|agy|grok> [--round <n>] --output <session-dir>/local-review-evidence.json`.
2. **Subagent (`subagent`)**: invoke an independent subagent (never self-review) to write findings JSON (including `reviewed_head_sha`) to `<session-dir>/subagent-review-input.json`, then run `orchestune review record-subagent --pr <PR_NUMBER> --input <session-dir>/subagent-review-input.json --output <session-dir>/local-review-evidence.json [--reviewer <name>] [--round <n>] [--expected-head <sha>]` (`--expected-head <sha>` is required if omitted from the input JSON).
3. **Judgments & HEAD re-verification**: write `<session-dir>/review-reply.md` (`orchestune-review-judgments` table), post as a PR comment (`<!-- orchestune:review-reply -->` if no re-review), and if a fix advances HEAD, re-run CI, push, and re-run the backend command before `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <reviewer> --review-reply <session-dir>/review-reply.md --local-review-evidence <session-dir>/local-review-evidence.json`.
