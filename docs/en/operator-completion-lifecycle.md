# Operator completion and GC lifecycle

For dispatcher-launched (`owner_kind=dispatch`) and claimed interactive
(`owner_kind=interactive`) worktrees, run `orchestune agent complete` for the task
outcome. It posts the fixed Outcome, confirms its result label, saves durable
handoff/replay evidence, and preserves the worktree. Do not remove
the worktree as part of completion. The dispatch cycle handles dispatcher
worktrees. For an interactive task after its PR is merged, run the local GC
command from the primary checkout:

```bash
orchestune gc
orchestune gc --apply
```

Review the preview before applying it. Standalone GC physically collects interactive
claims; Dispatcher collects dispatch worktrees through the same guarded collector.
Both discover label-confirmed journal/receipt generations and pending policies even
without active entries or in-progress labels. GC can change Issue labels/comments,
close approved subjects, and launch independent not-needed review. Without Dispatcher,
rerun GC; cloud review needs routine credentials. Unknown launch results remain pending
unless the provider can reconcile the saved attempt ID; never launch again blindly. Unresolved launches escalate to human review after the configured review timeout; the policy and dependency remain pending.
Independent approval uses the exact operation marker, not a generic result label.

Save pending policy context and replay receipts before active/claim collection.
`done` requires matching Outcome and merged PR/head/base/owner evidence. Dirty
blocked/not-needed worktrees remain; unapproved not-needed produces no GC completion
receipt or dependency completion. Worktree-free reservations never enter removal.
The same resolved state path shares a reentrant ledger lock across bounded remote
operations and saves; physical GC also holds the claim lock. Different state paths
are separate exclusion domains. Legacy `handed_off_to_gc` stays held until verified
migration; recover publication with the original completion ID and matching claim marker.

A retained worktree keeps its claim marker, and GC saves a `gc-release` recovery
receipt in the same write that removes the active entry (an operator `release`
receipt from `orchestune recover --apply` for a stopped, handed-off local `blocked`
generation follows the same takeover verification). The next claim of that
Issue reuses the same worktree, branch, HEAD, index and uncommitted files only after
it matches the receipt with the completion journal and replay evidence, confirms the
released execution has stopped, and finds every retained change inside its own
footprint. It never resets, cleans, stashes or commits the retained work, and the
rollback of a failed launch never deletes the reused worktree or branch. The receipt records the
takeover as `prepared`, `active_saved` and `completed`, so an interrupted claim resumes
with the same old and new generations. Without that evidence claim stops with
`claim_id_mismatch`, naming the old claim, branch, path and missing evidence for
manual review; do not rewrite the marker by hand. Released generations, including
GC-released ones, are never restored from launch journals or labels.


## Releasing orphaned claims after moving a repository

Moving a checkout or copying its run state to another VM can leave claims held
with `repository identity differs`. For a closed or merged issue, preview
`orchestune gc` and apply the release with `orchestune gc --apply`.

For an open issue, preview the explicit ledger release with the following command.
Add `--apply` when ready to release the claim.

```bash
orchestune recover --issue <N> --reason "moved to another VM" --allow-repo-mismatch
```

Both paths require the recorded worktree to be absent when the repository
identity differs. They retain any existing worktree and hold claims with a
running process, uncertain or external execution, or unfinished completion.
A successful release records a receipt and leaves branches and markers intact.

## Restarting a completed blocked local task

For an interactive local task whose `blocked` Outcome is already handed off, a human
must first resolve its blocker and set the open Issue to the in-progress state. From
the primary checkout, preview the explicit restart with
`orchestune recover --issue <N>`,
then apply the same request with `--apply`.

Applying the restart preserves the old Outcome, journal, and replay receipt,
keeps the branch, worktree, and footprint, and assigns a new generation so work
continues in the reported worktree without a separate claim. Retry the same old claim
ID and reason to reconcile interrupted publication without rotating again; an old
`--completion-id` still replays its immutable result.

For a stopped local `dispatch` claim whose `blocked` Outcome is handed off, run `orchestune recover --issue <N> --apply` to automatically take over as `interactive` (or
release with `orchestune recover --apply`, requeue, and run
`orchestune agent claim <N> --apply`). Pending publication, live workers, external/cloud
claims, and out-of-footprint changes are rejected. CI/review gates still apply:
require successful CI for the current clean HEAD before `done`.

When resuming after an interruption, re-read the explicit session, claim/Issue, Git
status, PR, and evidence before continuing. A stage printed before interruption cannot
establish current readiness; a changed generation or worktree requires reconciliation.

## Amending a held footprint reservation

Editing an Issue body does not shrink or expand an already acquired reservation. For
an already claimed task, proceed to Step 2.6 and reconcile the declaration with the
held reservation; do not release other tasks' reservations or write outside the held
scope. If additional files are needed beyond a file reservation, stop editing them:

- **Interactive claim**: Add the needed files to the Issue `footprint` and run
  `orchestune agent claim <issue_number> --apply --amend-footprint` (omit `--apply` to
  preview). It widens the held reservation to the Issue footprint plus files already
  changed in the worktree, or reports the conflicting task and changes nothing. On
  conflict, revert the overlapping changes or wait for that task; an overlap with
  another interactive reservation only warns, as for a new claim. Never use it to
  shrink scope or take files another task holds.
- **Local dispatcher-launched task**: Before modifying files outside the reservation,
  run `orchestune agent claim <issue_number> --apply --amend-footprint --add-path <path>...`
  (do not edit the Issue footprint directly; amend updates it automatically). If
  rejected due to conflicts with another dispatch reservation, or when running in the
  cloud where local claims are unavailable, run
  `orchestune agent complete --apply --issue <issue_number> --result blocked --reason footprint-expansion-required`
  instead.

## Lifecycle boundaries between dispatcher-managed external runs and non-dispatcher runs

- **Dispatcher-managed external runs (`execution_origin="dispatch_external"`)**: Preserve the #1154 safety boundary by keeping the `active_worktrees` ledger entry and concurrency slot held until provider stop confirmation (`stopped`) or an operator stop-confirmation receipt is recorded. When the Issue already has `status:done`, emit only a completion-held notice without overwriting labels.
- **Non-dispatcher runs (`owner_kind="interactive"` / `execution_origin="external_unmanaged"`)**: Because the Dispatcher does not own external stop monitoring for these runs, once live state confirms `status:done` together with PR or `<!-- orchestune:outcome -->` evidence, the ledger entry is released without waiting for external stop confirmation and handed off to integration. For `owner_kind="interactive"` or dirty worktrees, the physical worktree, branch, and claim marker are retained while only the ledger release and `release` receipt are recorded.
- **`orchestune status` display**: `外部セッション` is shown only for dispatcher-managed external runs, while interactive sessions and PR-recovered entries are displayed distinctly as `対話セッション` (or `対話セッション (PR#<N>)` when a PR is observed) and `外部作業 (PR#<N>)`.
